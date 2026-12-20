"""约束两种工具路径中提供给模型的证据。"""

import json
import re

from agent.schemas import Evidence


MAX_MODEL_EVIDENCE_BYTES = 12 * 1024
MAX_TRACE_CANDIDATES = 5
LOG_FIELDS = (
    "timestamp", "event", "request_id", "trace_id", "status_code", "duration_ms",
    "order_status", "payment_status", "pool_size", "max_overflow", "pool_timeout_seconds",
    "payment_timeout_ms", "db_operation", "db_duration_ms", "db_wait_event_type",
    "blocking_sessions", "plan_node", "connection_acquired",
)
SPAN_FIELDS = (
    "service_name", "name", "kind", "spanId", "parentSpanId",
    "startTimeUnixNano", "endTimeUnixNano",
)
ROW_FIELDS = ("logs", "traces", "spans")
MAX_TRACE_SPANS = 20


def project_span(row: dict) -> dict:
    """只投影已知状态和由固定模板生成的摘要，不传递原始异常文本。"""
    span = {key: row[key] for key in SPAN_FIELDS if key in row}
    status = row.get("status")
    if not isinstance(status, dict):
        status = {}
    code = status.get("code")
    if code in ("STATUS_CODE_ERROR", 2, "2"):
        span["status_code"] = "STATUS_CODE_ERROR"
    elif not isinstance(code, bool) and code in ("STATUS_CODE_OK", 1, "1"):
        span["status_code"] = "STATUS_CODE_OK"

    for attr in row.get("attributes") or []:
        if not isinstance(attr, dict) or attr.get("key") not in (
            "http.response.status_code", "http.status_code",
        ):
            continue
        value = attr.get("value")
        if isinstance(value, dict):
            http = str(value.get("intValue", value.get("stringValue", "")))
            if re.fullmatch(r"[1-5][0-9]{2}", http):
                span["http_status_code"] = int(http)
                if attr["key"] == "http.response.status_code":
                    break

    message = status.get("message")
    if not isinstance(message, str) or not message:
        return span
    message = message[:512]
    kind = message.partition(":")[0].rsplit(".", 1)[-1]
    if kind in ("ConnectError", "ConnectTimeout", "ReadTimeout", "TimeoutError", "ConnectionError"):
        span["error_type"] = kind
    if kind == "ConnectError" and "No address associated with hostname" in message:
        span["error_summary"] = "主机名无法解析"
    elif kind == "TimeoutError":
        pool = re.search(
            r"QueuePool limit of size ([0-9]{1,6}) overflow (-?[0-9]{1,6}) reached, "
            r"connection timed out, timeout ([0-9]{1,5}(?:\.[0-9]{1,6})?)\b", message,
        )
        if pool:
            size, overflow, timeout = pool.groups()
            span["error_summary"] = (
                f"连接池等待超时，池大小 {size}，额外连接上限 {overflow}，等待上限 {timeout} 秒"
            )
    return span


def span_priority(span: dict) -> tuple[bool, bool, bool]:
    return ("error_summary" in span, "error_type" in span,
            span.get("status_code") == "STATUS_CODE_ERROR"
            or str(span.get("http_status_code", "")).startswith("5"))


def trace_details(spans: list[dict]) -> dict:
    """超出展示上限时优先保留有具体错误原因的 Span，再恢复原顺序。"""
    indices = sorted(range(len(spans)), key=lambda i: span_priority(spans[i]), reverse=True)
    return {
        "spans": [spans[i] for i in sorted(indices[:MAX_TRACE_SPANS])],
        "span_count": len(spans),
        "possibly_truncated": len(spans) > MAX_TRACE_SPANS,
    }


def model_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def fits_model_budget(value: dict) -> bool:
    return len(model_json(value).encode("utf-8")) <= MAX_MODEL_EVIDENCE_BYTES


METRIC_UNITS = {
    "errors": "错误请求数/秒",
    "requests": "请求数/秒",
    "latency_p95": "秒",
    "pool_timeouts": "累计超时次数",
    "pool_in_use": "连接数",
    "up": "抓取状态（0 失败，1 成功）",
}


def metric_context(record: Evidence) -> dict:
    """解释窗口内的样本极值，不从汇总值推算比例或持续时间。"""
    metric = record.query.get("metric", "up")
    obs = record.observations
    context = {
        "unit": METRIC_UNITS.get(metric, "未知"),
        "scope": "该服务查询窗口内返回的有效样本，minimum 和 maximum 是极值",
    }
    if metric in ("errors", "requests", "latency_p95"):
        context["lookback_seconds"] = 30
    if record.quality == "empty" or not obs.get("sample_count"):
        context["interpretation"] = "没有有效样本，指标值未知，无法判断抓取是否失败"
    elif metric == "up":
        bounds = (obs.get("minimum"), obs.get("maximum"))
        context["interpretation"] = {
            (0, 0): "返回的样本均为抓取失败",
            (0, 1): "同时观测到抓取失败和成功",
            (1, 1): "返回的样本均为抓取成功",
        }.get(bounds, "抓取状态未知")
    elif metric == "errors":
        context["interpretation"] = "错误速率，错误占比未知，不能将极值换算为百分比"
    return context


def model_evidence(record: Evidence) -> dict:
    """保证每条模型可见证据不超过 UTF-8 JSON 大小限制。"""
    data = record.model_dump(
        mode="json",
        include={
            "evidence_id", "service_names", "kind", "query",
            "quality", "observations", "truncated",
        },
    )

    observations = data["observations"]
    if record.kind == "metrics":
        data["metric_context"] = metric_context(record)

    data["truncated"] = record.truncated or bool(
        observations.get("possibly_truncated")
    )

    # 未超过大小限制时，直接返回。
    if fits_model_budget(data):
        return data

    data["truncated"] = True

    # 提取需要逐条控制大小的明细。
    rows_by_field = {
        key: observations[key]
        for key in ROW_FIELDS
        if isinstance(observations.get(key), list)
    }

    # 保留简单数值字段和日志统计信息。
    trimmed = {
        key: value
        for key, value in observations.items()
        if isinstance(value, (bool, int, float))
        or key in ("event_counts", "status_code_counts")
    }

    trimmed.update({key: [] for key in rows_by_field})
    data["observations"] = trimmed

    # 如果仍然超出限制，优先移除查询参数。
    if not fits_model_budget(data):
        data["query"] = {}

    # 保留原来的最终大小保护。
    if not fits_model_budget(data):
        trimmed = {key: [] for key in rows_by_field}
        data["observations"] = trimmed

    # 在剩余空间内逐条加入日志、Trace 和 Span。
    for key, rows in rows_by_field.items():
        order = range(len(rows))
        if key == "spans":
            order = sorted(order, key=lambda i: span_priority(rows[i]), reverse=True)
        kept = []
        for i in order:
            row = rows[i]
            trimmed[key].append(row)

            if not fits_model_budget(data):
                trimmed[key].pop()

                if key == "logs" and "display_truncated" in trimmed:
                    trimmed["display_truncated"] = True
            else:
                kept.append(i)
        if key == "spans":
            trimmed[key] = [rows[i] for i in sorted(kept)]

    return data
