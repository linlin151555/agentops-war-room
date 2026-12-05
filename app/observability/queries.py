"""Bounded, read-only HTTP queries. No shell, Docker controls, or expected-answer reads."""

from datetime import datetime, timezone
import json
import re

import httpx


SERVICES = {"order", "payment"}
MAX_EVIDENCE_RESPONSE_BYTES = 2 * 1024 * 1024
METRICS = {
    "requests": 'sum(rate(http_server_requests_total{{service_name="{service}"}}[30s]))',
    "errors": 'sum(rate(http_server_errors_total{{service_name="{service}"}}[30s]))',
    "latency_p95": 'histogram_quantile(0.95, sum by (le) (rate(http_server_duration_seconds_bucket{{service_name="{service}"}}[30s])))',
    "pool_timeouts": 'db_pool_wait_timeouts_total{{service_name="{service}"}}',
    "pool_in_use": 'db_pool_checked_out{{service_name="{service}"}}',
    "up": 'up{{job="agentops",service_name="{service}"}}',
}


class ResponseTooLargeError(ValueError):
    """遥测响应超出单次读取预算。"""


def utc(value: str | datetime) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(result, datetime) or result.tzinfo is None:
        raise ValueError("Time must include a timezone, e.g. 2026-11-04T03:00:00Z")
    return result.astimezone(timezone.utc)


def window(service, start, end):
    if service not in SERVICES:
        raise ValueError("service must be order or payment")
    start, end = utc(start), utc(end)
    if not 0 < (end - start).total_seconds() <= 3600:
        raise ValueError("Evidence window must be >0 and <=3600 seconds")
    return start, end


def valid_id(value, *, trace_id=False):
    expression = r"[0-9a-f]{32}" if trace_id else r"[A-Za-z0-9_-]{1,64}"
    if not isinstance(value, str) or not re.fullmatch(expression, value):
        raise ValueError("Invalid trace_id" if trace_id else "Invalid request_id/event")
    return value


class EvidenceClient:
    def __init__(self, *, prometheus="http://127.0.0.1:9090", loki="http://127.0.0.1:3100",
                 tempo="http://127.0.0.1:3200", transport=None):
        self.prometheus, self.loki, self.tempo = prometheus.rstrip("/"), loki.rstrip("/"), tempo.rstrip("/")
        self.http = httpx.Client(timeout=10, trust_env=False, transport=transport)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    def get(self, url, params=None):
        body = bytearray()
        with self.http.stream("GET", url, params=params, headers={"Accept": "application/json"}) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(body) + len(chunk) > MAX_EVIDENCE_RESPONSE_BYTES:
                    raise ResponseTooLargeError(
                        f"Evidence response exceeds {MAX_EVIDENCE_RESPONSE_BYTES} bytes"
                    )
                body.extend(chunk)
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError("Evidence response must be a JSON object")
        if result.get("status") == "error":
            raise RuntimeError(f"Evidence backend error: {result.get('errorType', 'unknown')}")
        return result

    def query_metrics(self, service, start, end, metric="errors"):
        start, end = window(service, start, end)
        if metric not in METRICS:
            raise ValueError("Unknown metric")
        query = METRICS[metric].format(service=service)
        return self.get(self.prometheus + "/api/v1/query_range", {
            "query": query, "start": start.timestamp(), "end": end.timestamp(), "step": "2s"})

    def query_logs(self, service, start, end, *, request_id=None, trace_id=None, event=None, limit=200):
        start, end = window(service, start, end)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit must be 1..1000")
        query = '{job="agentops",service_name=' + json.dumps(service) + '} | json | __error__=""'
        for key, value in [("request_id", request_id), ("trace_id", trace_id), ("event", event)]:
            if value is not None:
                valid_id(value, trace_id=key == "trace_id")
                query += f" | {key}=" + json.dumps(value)
        return self.get(self.loki + "/loki/api/v1/query_range", {
            "query": query, "start": str(int(start.timestamp() * 1e9)), "end": str(int(end.timestamp() * 1e9)),
            "limit": limit, "direction": "forward"})

    def get_trace(self, trace_id):
        return self.get(self.tempo + "/api/traces/" + valid_id(trace_id, trace_id=True))

    def search_traces(self, service, start, end):
        start, end = window(service, start, end)
        return self.get(self.tempo + "/api/search", {"q": '{ resource.service.name = ' + json.dumps(service) + ' }',
                                                     "start": int(start.timestamp()), "end": int(end.timestamp()), "limit": 20})


def trace_spans(payload):
    """Normalize Tempo's OTLP JSON aliases for verification/display."""
    rows = []
    for batch in payload.get("batches", payload.get("resourceSpans", [])):
        attrs = {item["key"]: item.get("value", {}).get("stringValue") for item in batch.get("resource", {}).get("attributes", [])}
        for scope in batch.get("scopeSpans", batch.get("instrumentationLibrarySpans", [])):
            for span in scope.get("spans", []):
                rows.append({"service_name": attrs.get("service.name"), **span})
    return rows


def log_rows(payload):
    rows = []
    for stream in payload.get("data", {}).get("result", []):
        for timestamp, line in stream.get("values", []):
            rows.append({"loki_timestamp_ns": timestamp, **json.loads(line)})
    return sorted(rows, key=lambda row: row["loki_timestamp_ns"])
