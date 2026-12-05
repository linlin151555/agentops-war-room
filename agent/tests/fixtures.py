"""测试用的固定时间窗、遥测响应和报告草稿。"""

import json
from datetime import datetime, timedelta, timezone

from agent.schemas import IncidentCreate


START = datetime(2026, 11, 13, 2, tzinfo=timezone.utc)
END = START + timedelta(minutes=3)
TRACE_ID = "1234567890abcdef" * 2


def incident() -> IncidentCreate:
    return IncidentCreate(service_name="order", start=START, end=END, symptom="检查 Order")


def metric_payload(*values: str) -> dict:
    result = []
    if values:
        samples = [[START.timestamp() + index * 2, value] for index, value in enumerate(values)]
        result.append({"values": samples})
    return {"status": "success", "data": {"resultType": "matrix", "result": result}}


def log_payload(*rows: dict) -> dict:
    start_ns = int(START.timestamp() * 1_000_000_000)
    values = [[str(start_ns + index), json.dumps(row)] for index, row in enumerate(rows)]
    return {"status": "success", "data": {"result": [{"values": values}]}}


def trace_payload() -> dict:
    return {
        "resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "order"}}]},
            "scopeSpans": [{"spans": [{
                "name": "POST /orders",
                "spanId": "1234567890abcdef",
                "startTimeUnixNano": str(int((START.timestamp() + 1) * 1_000_000_000)),
                "endTimeUnixNano": str(int((START.timestamp() + 2) * 1_000_000_000)),
            }]}],
        }],
    }


def draft(*evidence_ids: str) -> dict:
    return {
        "conclusion": "insufficient_evidence",
        "summary": "基于本次查询记录整理观测。",
        "findings": [
            {"statement": "本次调查完成了一次查询。", "evidence_ids": [evidence_id]}
            for evidence_id in evidence_ids
        ],
        "hypotheses": [],
        "missing_evidence": [],
        "recommendations": [],
    }
