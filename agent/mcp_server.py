"""通过 MCP 提供本地、只读的监控查询。"""

import math
import os
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from pydantic import Field
from collections import Counter

from mcp.server import MCPServer

from agent.investigation.projection import LOG_FIELDS, model_evidence, project_span, trace_details
from agent.schemas import BUSINESS_EVENTS, MAX_LOG_ROWS, Evidence, ServiceName, validate_log_query
from agent.storage import ROOT, EvidenceStore
from app.observability.queries import EvidenceClient, log_rows, trace_spans, window
from agent.investigation.selection import failure_kind, normalize_trace_id, trace_summary

MAX_LOG_SAMPLES = 12

MetricName = Literal[
    "up", "requests", "errors", "latency_p95",
    "pool_timeouts", "pool_in_use",
]

def pick(row: dict, fields: tuple[str, ...]) -> dict:
    return {field: row[field] for field in fields if field in row}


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


def select_log_samples(logs: list[dict]) -> list[dict]:
    """在固定展示数量内，优先保留异常请求和正常交易对照。"""

    # 1. 日志没有超过展示数量时，直接全部返回。
    if len(logs) <= MAX_LOG_SAMPLES:
        return logs

    # 2. 保存不同类型日志的原始行号。
    errors, successes, responses, ordinary = [], [], [], []
    kinds = {}

    for i, row in enumerate(logs):
        kind = failure_kind(row)

        if kind:
            errors.append(i)
            kinds[i] = kind

        elif (
            row.get("order_status") == "PAID"
            or row.get("payment_status") == "SUCCEEDED"
        ):
            successes.append(i)

        elif str(row.get("status_code")) == "201":
            responses.append(i)

        elif str(row.get("status_code")) == "200":
            ordinary.append(i)

    # 3. 保留一笔成功交易及其对应的 HTTP 201。
    chosen = []

    if successes:
        chosen.append(successes[0])

        rid = logs[successes[0]].get("request_id")

        match = next(
            (
                i for i in responses
                if rid and logs[i].get("request_id") == rid
            ),
            None,
        )

        if match is not None:
            chosen.append(match)

    elif responses or ordinary:
        chosen.append((responses or ordinary)[0])

    # 4. 有请求 ID 的异常优先。
    # 同等条件下，业务异常优先于 HTTP 错误。
    errors.sort(
        key=lambda i: (
            not logs[i].get("request_id"),
            kinds[i].startswith("http_"),
        )
    )

    seen_kinds, seen_ids = set(), set()

    # 5. 优先覆盖不同异常类型和不同请求。
    for i in errors:
        rid = logs[i].get("request_id")

        if kinds[i] not in seen_kinds and rid and rid not in seen_ids:
            chosen.append(i)
            seen_kinds.add(kinds[i])
            seen_ids.add(rid)

    # 6. 继续覆盖尚未展示的失败请求。
    for i in errors:
        rid = logs[i].get("request_id")

        if rid and rid not in seen_ids:
            chosen.append(i)
            seen_ids.add(rid)

    # 7. 补充尚未展示的异常类型。
    for i in errors:
        if kinds[i] not in seen_kinds:
            chosen.append(i)
            seen_kinds.add(kinds[i])

    # 8. 按优先级补足剩余展示位置。
    ranked = (
        chosen
        + errors
        + successes
        + responses
        + list(range(len(logs)))
    )

    # 9. 按原始行号去重，最多取 12 条。
    indices = list(dict.fromkeys(ranked))[:MAX_LOG_SAMPLES]

    # 10. 按时间顺序返回最终样本。
    return [logs[i] for i in sorted(indices)]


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
    failed_ids: set[str] = set()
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

            # 记录已经展示的异常日志所关联的 Trace ID。
            for row in visible.get("logs", []):
                if row.get("trace_id") and failure_kind(row):
                    failed_ids.add(row["trace_id"])

            # 保留原来的 Trace 访问范围控制。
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

        # 1. 查询 Loki 原始日志。
        with client_factory() as client:
            payload = client.query_logs(
                service_name, start, end,
                request_id=request_id,
                trace_id=trace_id,
                event=event,
                limit=limit,
            )

        # 2. 解析并过滤业务日志。
        rows = log_rows(payload)
        logs = []

        for row in rows:
            if row.get("event") not in BUSINESS_EVENTS or row.get("path") == "/lab/faults":
                continue

            item = pick(row, LOG_FIELDS)
            item["trace_id"] = normalize_trace_id(item.get("trace_id"))
            logs.append(item)

        # 3. 在截取日志之前，统计全部匹配的业务事件。
        event_counts = Counter(
            item["event"] for item in logs
        )

        # 4. 统计所有具有 HTTP 状态码的日志。
        status_code_counts = Counter(
            str(item["status_code"]) for item in logs
            if item.get("status_code") is not None
        )

        # 5. 判断 Loki 查询结果是否可能被上限截断。
        upstream_may_be_truncated = len(rows) >= limit

        # 6. 优先选择异常请求，并保留正常交易对照。
        shown = select_log_samples(logs)

        # 7. 判断是否存在未展示的日志明细。
        display_truncated = len(logs) > len(shown)

        # 8. 保存原始响应和整理后的证据。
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
                "returned_rows": len(rows),
                "event_counts": dict(event_counts),
                "status_code_counts": dict(status_code_counts),
                "upstream_may_be_truncated": upstream_may_be_truncated,
                "display_truncated": display_truncated,
                "possibly_truncated": (
                    upstream_may_be_truncated or display_truncated
                ),
            },
            observed=bool(logs),
        )
    
    @server.tool(structured_output=True)
    def search_traces(service_name: ServiceName) -> Evidence:
        """搜索本次调查窗口内的 Trace，返回候选编号。"""

        # 1. 查询 Tempo 原始响应。
        with client_factory() as client:
            payload = client.search_traces(
                service_name,
                start,
                end,
            )

        # 2. 获取当前调查已经发现的异常 Trace ID。
        with archive_lock:
            linked = failed_ids.copy()

        # 3. 整理、排序并选择候选。
        observations = trace_summary(
            payload,
            service_name,
            linked,
        )

        # 4. 保存原始响应和整理后的证据。
        return save_evidence(
            source="tempo",
            kind="trace_search",
            service=service_name,
            query={
                "service_name": service_name,
            },
            payload=payload,
            observations=observations,
            observed=bool(observations["traces"]),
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
                **project_span(row),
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
            observations=trace_details(spans),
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
