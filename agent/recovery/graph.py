"""编排调查、方案准备、独立验证、人工审批和目标环境恢复。"""

import asyncio
import logging
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent.mcp_client import open_mcp_client, call_evidence
from agent.investigation.service import InvestigationService
from agent.recovery.state import RecoveryState
from agent.recovery.actions import ActionPlan, ActionRejected, PAYMENT_BASELINE_ID, prepare_action
from agent.recovery.store import RecoveryStore
from agent.storage import EvidenceStore
from app.models import FaultSettings
from agent.recovery.verification import verify_action
from agent.recovery.execution import (
    LOAD_CONCURRENCY,
    LOAD_COUNT,
    MAX_RECOVERY_DURATION_MS,
    PrimaryLab,
    execute_live,
)

logger = logging.getLogger(__name__)


async def real_investigate(
    state: RecoveryState,
    investigations: InvestigationService,
):
    incident_id = state["incident_id"]

    incident = investigations.incidents[incident_id]

    request_key = UUID(
        state["remediation_id"].removeprefix("rem_")
    )

    job = await investigations.start(
        incident_id,
        request_key,
    )

    investigation_id = job["investigation_id"]

    while investigations.jobs[investigation_id]["status"] in {
        "queued",
        "running",
    }:
        await asyncio.sleep(0.2)

    job = investigations.jobs[investigation_id]

    if (
        job["status"] != "completed"
        or not job["report_available"]
    ):
        raise RuntimeError(
            f"investigation_failed:{job['stop_reason']}"
        )

    store = EvidenceStore(
        investigations.investigation_dir,
        investigation_id=investigation_id,
    )

    async with open_mcp_client(incident, store) as client:
        order_log = await call_evidence(
            client,
            "query_logs",
            {
                "service_name": "order",
                "event": "payment_timeout",
                "limit": 100,
            },
            incident=incident,
            store=store,
        )

        payment_log = await call_evidence(
            client,
            "query_logs",
            {
                "service_name": "payment",
                "event": "request_completed",
                "limit": 100,
            },
            incident=incident,
            store=store,
        )

    return {
        "investigation_id": investigation_id,
        "investigation_summary": incident.symptom,
        "report_ref": f"{investigation_id}/report.json",
        "evidence_ids": [
            order_log.evidence_id,
            payment_log.evidence_id,
        ],
    }


def plan_state_update(plan: ActionPlan) -> dict:
    return {
        "policy_status": "prepared",
        "action_id": plan.action_id,
        "action_summary": (
            f"Restore Payment delay from "
            f"{plan.expected_before.delay_seconds}s to "
            f"{plan.desired_after.delay_seconds}s"
        ),
        "plan_digest": plan.plan_digest,
        "target": plan.target,
        "target_environment": plan.target_environment,
        "baseline_id": plan.baseline_id,
    }


def prepare_plan(
    state: RecoveryState,
    recovery_store: RecoveryStore,
    *,
    evidence_root: Path,
    current: FaultSettings,
    timeout_seconds: float,
):
    remediation_id = state["remediation_id"]

    existing = recovery_store.get(remediation_id)

    if existing is not None:
        if (
            existing["incident_id"] != state["incident_id"]
            or existing["investigation_id"] != state["investigation_id"]
        ):
            raise ValueError("恢复任务与已有业务记录不匹配")

        if existing["status"] == "rejected":
            return {
                "policy_status": "rejected",
                "rejection_reason": existing["rejection_reason"],
            }

        plan = ActionPlan.model_validate_json(existing["plan_json"])

        return plan_state_update(plan)

    evidence_store = EvidenceStore(
        evidence_root,
        investigation_id=state["investigation_id"],
    )

    payload = {
        "action": "restore_payment_baseline",
        "target": "payment",
        "baseline_id": PAYMENT_BASELINE_ID,
        "reason": (
            "Observed Order payment timeout and "
            "correlated slow Payment request"
        ),
        "evidence_ids": state["evidence_ids"],
    }

    try:
        plan = prepare_action(
            payload,
            remediation_id=remediation_id,
            store=evidence_store,
            current=current,
            timeout_seconds=timeout_seconds,
        )

    except (ActionRejected, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            reason = exc.errors()[0]["type"]
        else:
            reason = str(exc)

        recovery_store.save_rejection(
            remediation_id=remediation_id,
            incident_id=state["incident_id"],
            investigation_id=state["investigation_id"],
            reason=reason,
        )

        logger.info("Plan rejected for %s: %s", remediation_id, reason)

        return {
            "policy_status": "rejected",
            "rejection_reason": reason,
        }

    recovery_store.save_plan(
        incident_id=state["incident_id"],
        plan=plan,
    )

    return plan_state_update(plan)


def after_prepare_plan(state: RecoveryState):
    if state["policy_status"] == "prepared":
        return "verify"

    return "stop"


def verify_plan(
    state: RecoveryState,
    recovery_store: RecoveryStore,
):
    remediation_id = state["remediation_id"]

    plan = recovery_store.get_plan(remediation_id)

    if plan is None:
        raise ValueError("找不到已准备的恢复方案")

    if (
        plan.remediation_id != remediation_id
        or plan.investigation_id != state["investigation_id"]
        or plan.action_id != state["action_id"]
        or plan.plan_digest != state["plan_digest"]
    ):
        raise ValueError("恢复方案与当前图状态不一致")

    record = recovery_store.get_verification(remediation_id)

    if record is None:

        record = verify_action(plan)

        recovery_store.save_verification(record)

    else:

        if (
            record["action_id"] != plan.action_id
            or record["plan_digest"] != plan.plan_digest
        ):
            raise ValueError("已有验证记录与当前方案不一致")

    logger.info("Verification %s for %s passed=%s", record["verification_id"],
                remediation_id, record["passed"])

    return {
        "verification_id": record["verification_id"],
        "verification_passed": record["passed"],
        "verification_environment": record["verification_environment"],
        "verification_reason": record["reason"],
    }


def after_verify_plan(state: RecoveryState):
    if state["verification_passed"]:
        return "approval"

    return "stop"


def approval_matches(
    state: RecoveryState,
    approval: dict,
) -> bool:
    return (
        approval["remediation_id"] == state["remediation_id"]
        and approval["action_id"] == state["action_id"]
        and approval["verification_id"] == state["verification_id"]
        and approval["plan_digest"] == state["plan_digest"]
        and state["verification_passed"] is True
    )


def wait_for_approval(
    state: RecoveryState,
    recovery_store: RecoveryStore,
):
    decision = interrupt({
        "remediation_id": state["remediation_id"],
        "investigation_id": state["investigation_id"],

        "action_id": state["action_id"],
        "action_summary": state["action_summary"],
        "plan_digest": state["plan_digest"],

        "target": state["target"],
        "target_environment": state["target_environment"],
        "baseline_id": state["baseline_id"],

        "evidence_ids": state["evidence_ids"],

        "verification_id": state["verification_id"],
        "verification_passed": state["verification_passed"],
        "verification_environment": state["verification_environment"],

        "post_check_criteria": {
            "order_count": LOAD_COUNT,
            "concurrency": LOAD_CONCURRENCY,
            "required_paid_count": LOAD_COUNT,
            "allowed_5xx": 0,
            "max_duration_ms": MAX_RECOVERY_DURATION_MS,
        },
    })

    approval_id = decision["approval_id"]

    approval = recovery_store.get_approval(
        state["remediation_id"]
    )

    if (
        approval is None
        or approval["approval_id"] != approval_id
        or not approval_matches(state, approval)
    ):
        return {
            "approval_id": approval_id,
            "approval_decision": "conflict",
        }

    return {
        "approval_id": approval_id,
        "approval_decision": approval["decision"],
    }


def after_approval(state: RecoveryState):
    if state["approval_decision"] == "approve":
        return "execute"

    return "stop"


def build_recovery_graph(
    checkpointer: BaseCheckpointSaver,
    recovery_store: RecoveryStore,
    *,
    target: PrimaryLab,
    investigations: InvestigationService,
):
    graph = StateGraph(RecoveryState)

    async def investigate_node(state: RecoveryState):
        return await real_investigate(
            state,
            investigations,
        )

    async def prepare_plan_node(state: RecoveryState):
        current = await target.read_faults()

        return prepare_plan(
            state,
            recovery_store,
            evidence_root=investigations.investigation_dir,
            current=current,
            timeout_seconds=target.timeout_seconds,
        )

    def verify_plan_node(state: RecoveryState):
        return verify_plan(state, recovery_store)

    def approval_node(state: RecoveryState):
        return wait_for_approval(state, recovery_store)

    async def execute_node(state: RecoveryState):
        return await execute_live(
            state,
            recovery_store,
            target,
        )

    # 节点名写入 Checkpoint，保留已持久化的恢复路径。
    graph.add_node("real_investigate", investigate_node)
    graph.add_node("prepare_plan", prepare_plan_node)
    graph.add_node("verify_plan", verify_plan_node)
    graph.add_node("wait_for_approval", approval_node)
    graph.add_node("execute_live", execute_node)

    graph.add_edge(START, "real_investigate")
    graph.add_edge("real_investigate", "prepare_plan")

    graph.add_conditional_edges(
        "prepare_plan",
        after_prepare_plan,
        {
            "verify": "verify_plan",
            "stop": END,
        },
    )

    graph.add_conditional_edges(
        "verify_plan",
        after_verify_plan,
        {
            "approval": "wait_for_approval",
            "stop": END,
        },
    )

    graph.add_conditional_edges(
        "wait_for_approval",
        after_approval,
        {
            "execute": "execute_live",
            "stop": END,
        },
    )

    graph.add_edge("execute_live", END)

    return graph.compile(checkpointer=checkpointer)
