"""阶段 C 的证据核对、关联和补查规则。"""

import json
import re

from agent.investigation.budget import MAX_TOOLS as MAX_TOOL_ATTEMPTS
from agent.investigation.multi_state import FollowupPlan, MultiInvestigationState, PaymentCheck
from agent.investigation.reporting import verified_raw_ref
from agent.investigation.selection import normalize_trace_id
from agent.schemas import Evidence
from agent.storage import EvidenceStore


FOLLOWUP_TASK = "followup:payment"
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
        if receipt["status"] == "skipped" and task_id.startswith("initial:"):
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


def payment_check(record: Evidence, row: dict, signal: str) -> FollowupPlan | None:
    common: PaymentCheck = {
        "task_id": FOLLOWUP_TASK, "service_name": "payment", "tool_budget": 1,
        "evidence_id": record.evidence_id,
        "reason": f"{record.kind} 观测到 {signal}",
        "question": "同一请求在 Payment 侧有哪些处理结果和耗时记录？",
    }
    if signal in {"payment_unavailable", "Order POST 连接失败"}:
        return {
            **common, "expert": "metrics", "tool_name": "query_metrics", "metric": "up",
            "question": "同一时间窗内，Payment 的监控抓取状态怎样？",
        }

    trace_id = normalize_trace_id(row.get("trace_id"))
    request_id = row.get("request_id")
    if not trace_id and not (
        isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id)
    ):
        return None
    pool = signal in {"payment_db_pool_timeout", "db.pool_hold TimeoutError"}
    if pool:
        common["question"] = "Payment 是否记录了同一请求的连接池等待超时？"
    return {
        **common, "expert": "logs_traces", "tool_name": "query_logs",
        "match_key": "trace_id" if trace_id else "request_id",
        "match_value": trace_id or request_id,
        "event": "db_pool_wait_timeout" if pool else None,
    }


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

    observed = [r for r in evidence.values() if r.quality == "observed"]
    details = [r for r in observed if r.kind == "trace"]
    rows = [(r, row) for r in observed if r.kind == "logs" and "order" in r.service_names
            for row in r.observations.get("logs", [])]

    # 按展开顺序核对各条链路，最后才考虑未展开的异常日志。
    for detail in details:
        for record, row in rows:
            if (row.get("trace_id") == detail.query.get("trace_id")
                    and row.get("event") in PAYMENT_FAILURES):
                plan = payment_check(record, row, row["event"])
                if plan:
                    return plan
        spans = detail.observations.get("spans", [])
        if any(s.get("service_name") == "payment" and s.get("name") == "db.pool_hold"
               and s.get("error_type") == "TimeoutError" for s in spans):
            return payment_check(detail, detail.query, "db.pool_hold TimeoutError")
        status = next((s["http_status_code"] for s in spans
                       if s.get("service_name") == "order" and s.get("name") == "POST /orders"
                       and s.get("http_status_code") in (503, 504)), None)
        if status:
            if any(s.get("service_name") == "order" and s.get("name") == "POST"
                   and s.get("kind") == "SPAN_KIND_CLIENT"
                   and s.get("error_type") in {"ConnectError", "ConnectTimeout", "ConnectionError"}
                   for s in spans):
                return payment_check(detail, detail.query, "Order POST 连接失败")
            return payment_check(detail, detail.query, f"POST /orders {status}")

    # 搜索可能只展开无关的 SELECT，仍可单独核对有明确异常的 Order 日志。
    for record, row in rows:
        if row.get("event") in PAYMENT_FAILURES:
            plan = payment_check(record, row, row["event"])
            if plan:
                return plan
    return None
