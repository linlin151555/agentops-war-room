"""通过 MCP 提供本地、只读的监控查询。"""

import math
import os
import re
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from pydantic import Field

from mcp.server import MCPServer

from agent.investigation.projection import LOG_FIELDS, MAX_TRACE_CANDIDATES, SPAN_FIELDS, model_evidence
from agent.schemas import BUSINESS_EVENTS, MAX_LOG_ROWS, Evidence, ServiceName, validate_log_query
from agent.storage import ROOT, EvidenceStore
from app.observability.queries import EvidenceClient, log_rows, trace_spans, window


MetricName = Literal[
    "up", "requests", "errors", "latency_p95",
    "pool_timeouts", "pool_in_use",
]

def pick(row: dict, fields: tuple[str, ...]) -> dict:
    return {field: row[field] for field in fields if field in row}


def normalize_trace_id(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{1,32}", value):
        if int(value, 16) != 0:
            return value.lower().zfill(32)
    return None


def summarize_metrics(payload: dict) -> dict:
    """从 Prometheus 响应中提取采样统计。"""
    values = []

    for series in payload["data"]["result"]:
        for _, raw_value in series["values"]:
            value = float(raw_value)
            if math.isfinite(value):
                values.append(value)

    result = {"sample_count": len(values)}
    if values:
        result.update(minimum=min(values), maximum=max(values))

    return result


def build_server(
    store: EvidenceStore,
    start: str | datetime,
    end: str | datetime,
    *,
    client_factory=None,
) -> MCPServer:
    """为一次调查创建一个 MCP Server。"""
    start, end = window("order", start, end)
    if client_factory is None:
        client_factory = EvidenceClient
    server = MCPServer("agentops-observability")
    archive_lock = Lock()

    known_traces: dict[str, ServiceName] = {}
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)

    def save_evidence(
        *, source, kind, service, query, payload, observations,
        observed,
    ) -> Evidence:
        with archive_lock:
            evidence = store.save(
                source=source,
                kind=kind,
                service=service,
                start=start,
                end=end,
                query=query,
                payload=payload,
                summary=f"{kind} ({service})",
                observations=observations,
                quality="observed" if observed else "empty",
            )

            visible = model_evidence(evidence)["observations"]
            for row in visible.get("logs", []) + visible.get("traces", []):
                if row.get("trace_id"):
                    known_traces.setdefault(row["trace_id"], service)

            return evidence

    @server.tool(structured_output=True)
    def query_metrics(
        service_name: ServiceName,
        metric: MetricName = "up",
    ) -> Evidence:
        """查询本次调查时间窗内的指标。"""
        with client_factory() as client:
            payload = client.query_metrics(service_name, start, end, metric)

        observations = summarize_metrics(payload)
        return save_evidence(
            source="prometheus",
            kind="metrics",
            service=service_name,
            query={"service_name": service_name, "metric": metric},
            payload=payload,
            observations=observations,
            observed=bool(observations["sample_count"]),
        )

    @server.tool(structured_output=True)
    def query_logs(
        service_name: ServiceName,
        request_id: str | None = None,
        trace_id: str | None = None,
        event: str | None = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LOG_ROWS, strict=True)] = 50,
    ) -> Evidence:
        """查询本次调查窗口内的业务日志。"""
        validate_log_query(event, limit)

        with client_factory() as client:
            payload = client.query_logs(
                service_name, start, end,
                request_id=request_id,
                trace_id=trace_id,
                event=event,
                limit=limit,
            )

        rows = log_rows(payload)
        logs = []

        for row in rows:
            if row.get("event") not in BUSINESS_EVENTS or row.get("path") == "/lab/faults":
                continue

            item = pick(row, LOG_FIELDS)
            item["trace_id"] = normalize_trace_id(item.get("trace_id"))
            logs.append(item)

        shown = logs[:12]

        return save_evidence(
            source="loki",
            kind="logs",
            service=service_name,
            query={
                "service_name": service_name,
                "request_id": request_id,
                "trace_id": trace_id,
                "event": event,
                "limit": limit,
            },
            payload=payload,
            observations={
                "logs": shown,
                "matched_rows": len(logs),
                "possibly_truncated": len(logs) > len(shown) or len(rows) >= limit,
            },
            observed=bool(logs),
        )
    
    @server.tool(structured_output=True)
    def search_traces(service_name: ServiceName) -> Evidence:
        """搜索本次调查窗口内的 Trace，返回候选编号。"""
        with client_factory() as client:
            payload = client.search_traces(service_name, start, end)

        traces = []

        for row in payload.get("traces", []):
            trace_id = normalize_trace_id(row.get("traceID"))
            if trace_id is None:
                continue

            item = pick(row, ("rootServiceName", "rootTraceName", "durationMs"))
            traces.append({"trace_id": trace_id, **item})

        return save_evidence(
            source="tempo",
            kind="trace_search",
            service=service_name,
            query={"service_name": service_name},
            payload=payload,
            observations={
                "traces": traces[:MAX_TRACE_CANDIDATES],
                "candidate_count": len(traces),
                "possibly_truncated": len(traces) > MAX_TRACE_CANDIDATES,
            },
            observed=bool(traces),
        )
    
    @server.tool(structured_output=True)
    def get_trace(trace_id: str) -> Evidence:
        """读取本次调查已经发现的 Trace。"""
        trace_id = normalize_trace_id(trace_id)
        if trace_id is None:
            raise ValueError("Trace ID 格式不正确")

        with archive_lock:
            service = known_traces.get(trace_id)

        if service is None:
            raise ValueError("这个 Trace ID 未在本次调查中发现")

        with client_factory() as client:
            payload = client.get_trace(trace_id)

        spans = []

        for row in trace_spans(payload):
            if row.get("service_name") not in {"order", "payment"}:
                continue

            started = int(row.get("startTimeUnixNano") or 0)
            finished = int(row.get("endTimeUnixNano") or 0)

            if not started or not finished or finished < started:
                continue
            if finished < start_ns or started > end_ns:
                continue

            spans.append({
                **pick(row, SPAN_FIELDS),
                "duration_ms": (finished - started) / 1_000_000,
            })

        if not any(span["service_name"] == service for span in spans):
            raise ValueError("这条 Trace 在调查窗口内没有发现来源服务的 Span")

        return save_evidence(
            source="tempo",
            kind="trace",
            service=service,
            query={"trace_id": trace_id},
            payload=payload,
            observations={
                "spans": spans[:20],
                "span_count": len(spans),
                "possibly_truncated": len(spans) > 20,
            },
            observed=True,
        )

    return server


def main() -> None:
    store = EvidenceStore(
        root=Path(os.environ.get("MCP_ARTIFACT_ROOT", ROOT)),
        investigation_id=os.environ["MCP_INVESTIGATION_ID"],
    )
    server = build_server(
        store,
        start=os.environ["MCP_WINDOW_START"],
        end=os.environ["MCP_WINDOW_END"],
    )
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
