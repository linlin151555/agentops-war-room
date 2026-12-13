"""阶段 C 的证据核对、关联和补查规则。"""

import json

from agent.investigation.multi_state import FollowupPlan, MultiInvestigationState
from agent.investigation.reporting import verified_raw_ref
from agent.schemas import Evidence
from agent.storage import EvidenceStore


FOLLOWUP_TASK = "followup:payment_up"
MAX_TOOL_ATTEMPTS = 5
PAYMENT_FAILURES = {"payment_timeout", "payment_unavailable", "payment_db_pool_timeout"}


def aggregate_evidence(state: MultiInvestigationState, store: EvidenceStore):
    incident = state["incident"]
    window = (incident.start, incident.end)
    receipts = state["branch_results"]
    evidence: dict[str, Evidence] = {}
    copies: dict[str, list[Evidence]] = {}
    tool_errors: list[str] = []
    missing: list[str] = []

    for task_id, receipt in sorted(receipts.items()):
        tool_errors.extend(f"{task_id}: {error}" for error in receipt["tool_errors"])
        missing.extend(f"{task_id}: {item}" for item in receipt["unresolved"])
        if receipt["status"] == "skipped":
            missing.append(f"{task_id} 本轮未分配任务")
        for record in receipt["evidence"]:
            if (
                record.investigation_id != store.investigation_id
                or (record.start, record.end) != window
                or record.raw_ref != f"raw/{record.evidence_id}.json"
            ):
                missing.append(f"{task_id} 的证据 {record.evidence_id} 归属、时间窗或引用不一致")
                continue
            copies.setdefault(record.evidence_id, []).append(record)

    if copies:
        try:
            index = json.loads(store.index_path.read_bytes())
            if not isinstance(index, dict):
                raise ValueError("证据索引必须是对象")
        except (OSError, ValueError):
            missing.append("无法读取本次调查的证据索引")
            index = {}

        for evidence_id, items in copies.items():
            try:
                archived = Evidence.model_validate(index[evidence_id])
                if (archived.start, archived.end) != window:
                    raise ValueError("归档时间窗与本次调查不一致")
                verified_raw_ref(store, evidence_id, archived)
            except (KeyError, ValueError, OSError) as exc:
                missing.append(f"{evidence_id} 未通过归档核对（{type(exc).__name__}）")
                continue
            if any(record != archived for record in items):
                missing.append(f"{evidence_id} 的回执与归档有冲突，已采用校验通过的归档")
            evidence[evidence_id] = archived

    return {
        "evidence": evidence,
        "tool_errors": tool_errors,
        "missing_evidence": list(dict.fromkeys(missing)),
        "tool_attempts": sum(receipt["tool_attempts"] for receipt in receipts.values()),
        "model_rounds": sum(receipt["model_calls"] for receipt in receipts.values()),
    }


def evidence_associations(evidence: dict[str, Evidence]) -> list[dict]:
    groups: dict[tuple[str, str], set[str]] = {}
    for record in evidence.values():
        if record.quality != "observed":
            continue
        if record.kind == "trace":
            rows = [record.query]
        else:
            rows = record.observations.get("logs", []) + record.observations.get("traces", [])
        for row in rows:
            for key in ("request_id", "trace_id"):
                value = row.get(key)
                if isinstance(value, str) and value:
                    groups.setdefault((key, value), set()).add(record.evidence_id)

    return [
        {"field": key, "value": value, "evidence_ids": sorted(ids)}
        for (key, value), ids in sorted(groups.items())
        if len(ids) > 1
    ]


def plan_followup(
    state: MultiInvestigationState,
    evidence: dict[str, Evidence],
    tool_attempts: int,
) -> FollowupPlan | None:
    if (
        state["incident"].service_name != "order"
        or not {"initial:metrics", "initial:logs_traces"}.issubset(state["plan"])
        or tool_attempts >= MAX_TOOL_ATTEMPTS
    ):
        return None

    for record in evidence.values():
        if record.kind != "logs" or record.quality != "observed" or "order" not in record.service_names:
            continue
        for row in record.observations.get("logs", []):
            event = row.get("event")
            if event in PAYMENT_FAILURES:
                return {
                    "task_id": FOLLOWUP_TASK,
                    "expert": "metrics",
                    "tool_name": "query_metrics",
                    "service_name": "payment",
                    "metric": "up",
                    "tool_budget": 1,
                    "evidence_id": record.evidence_id,
                    "question": "同一时间窗内，Payment 的监控抓取状态怎样？",
                    "reason": f"Order 日志观测到 {event}",
                }
    return None