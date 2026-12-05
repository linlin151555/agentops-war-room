"""约束两种工具路径中提供给模型的证据。"""

import json

from agent.schemas import Evidence


MAX_MODEL_EVIDENCE_BYTES = 12 * 1024
MAX_TRACE_CANDIDATES = 5
LOG_FIELDS = (
    "timestamp", "event", "request_id", "trace_id", "status_code", "duration_ms",
    "order_status", "payment_status", "pool_size", "max_overflow", "pool_timeout_seconds",
)
SPAN_FIELDS = (
    "service_name", "name", "kind", "spanId", "parentSpanId",
    "startTimeUnixNano", "endTimeUnixNano",
)
ROW_FIELDS = ("logs", "traces", "spans")


def model_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def fits_model_budget(value: dict) -> bool:
    return len(model_json(value).encode("utf-8")) <= MAX_MODEL_EVIDENCE_BYTES


def model_evidence(record: Evidence) -> dict:
    """留下完整记录，保证每条证据投影是有上限的 UTF-8 JSON。"""
    data = record.model_dump(
        mode="json",
        include={
            "evidence_id", "service_names", "kind", "query",
            "quality", "observations", "truncated",
        },
    )
    observations = data["observations"]
    data["truncated"] = record.truncated or bool(observations.get("possibly_truncated"))
    if fits_model_budget(data):
        return data

    data["truncated"] = True
    rows_by_field = {
        key: observations[key] for key in ROW_FIELDS if isinstance(observations.get(key), list)
    }
    trimmed = {
        key: value for key, value in observations.items()
        if isinstance(value, (bool, int, float))
    }
    trimmed.update({key: [] for key in rows_by_field})
    data["observations"] = trimmed
    if not fits_model_budget(data):
        data["query"] = {}
    if not fits_model_budget(data):
        trimmed = {key: [] for key in rows_by_field}
        data["observations"] = trimmed

    for key, rows in rows_by_field.items():
        for row in rows:
            trimmed[key].append(row)
            if not fits_model_budget(data):
                trimmed[key].pop()
    return data
