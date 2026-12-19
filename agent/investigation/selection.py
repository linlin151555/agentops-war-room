"""日志异常识别和 Trace 候选选择。"""
import math
import re

from agent.investigation.projection import MAX_TRACE_CANDIDATES


ERROR_EVENTS = {
    "payment_timeout",
    "payment_unavailable",
    "payment_db_pool_timeout",
    "db_pool_wait_timeout",
}

def normalize_trace_id(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{1,32}", value):
        if int(value, 16) != 0:
            return value.lower().zfill(32)
    return None


def failure_kind(row: dict) -> str | None:
    """识别日志对应的异常类型。"""

    # 1. 优先识别明确的业务异常事件。
    if row["event"] in ERROR_EVENTS:
        return row["event"]

    # 2. 识别订单异常状态。
    if row.get("order_status") in ("PAYMENT_FAILED", "PAYMENT_UNKNOWN"):
        return row["order_status"]

    # 3. 识别支付失败状态。
    if row.get("payment_status") == "FAILED":
        return "payment_failed"

    # 4. 识别 HTTP 5xx 错误。
    code = str(row.get("status_code", ""))

    if re.fullmatch(r"5[0-9]{2}", code):
        return f"http_{code}"

    # 5. 没有匹配到已知异常类型。
    return None


def error_signal(row):
    """True 表示有错误 Span，False 表示明确为零，None 表示缺少信息。"""
    stats = row.get("serviceStats")
    if not isinstance(stats, dict) or not stats:
        return None
    counts = [s.get("errorCount") if isinstance(s, dict) else None
              for s in stats.values()]
    if any(type(n) is int and n > 0 for n in counts):
        return True
    if all(type(n) is int and n == 0 for n in counts):
        return False
    return None


def trace_summary(payload, service, failed_ids=()):
    target = {"order": "POST /orders", "payment": "POST /payments"}[service]
    raw = payload.get("traces", [])
    candidates = []
    for row in raw:
        tid = normalize_trace_id(row.get("traceID"))
        if not tid:
            continue
        duration = row.get("durationMs")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
            duration = None
        candidates.append({
            "trace_id": tid,
            "rootServiceName": row.get("rootServiceName"),
            "rootTraceName": row.get("rootTraceName"),
            "durationMs": duration,
            "has_error": error_signal(row),
            "matches_failure_log": tid in failed_ids,
        })

    def priority(item):
        return (
            item["matches_failure_log"],
            item["rootTraceName"] == target,
            item["has_error"] is True,
            item["durationMs"] if item["durationMs"] is not None else -1,
        )

    candidates.sort(key=priority, reverse=True)
    shown = candidates[:MAX_TRACE_CANDIDATES]
    return {
        "traces": shown,
        "returned_count": len(raw),
        "candidate_count": len(candidates),
        "shown_count": len(shown),
        "possibly_truncated": len(raw) >= 20 or len(candidates) > len(shown),
    }
