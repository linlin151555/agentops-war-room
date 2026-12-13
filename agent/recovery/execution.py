"""目标实验环境恢复执行器、执行核对与业务复核。"""

import json

import httpx

from agent.recovery.actions import ActionPlan, TARGET_ENVIRONMENT
from agent.recovery.state import RecoveryState
from agent.recovery.store import RecoveryStore
from agent.recovery.verification import (
    VERIFY_PROJECT,
    calculate_plan_digest,
)
from app.models import FaultSettings
from app.scripts.lab import PROJECT, compose
from app.scripts.load import run as fixed_load


ORDER_URL = "http://127.0.0.1:8001"
PAYMENT_URL = "http://127.0.0.1:8002"

LOAD_COUNT = 6
LOAD_CONCURRENCY = 2
LOAD_INTERVAL = 0.1

MAX_RECOVERY_DURATION_MS = 2000


class ExecutionConflict(ValueError):
    """当前执行条件与批准方案不一致。"""


class PrimaryLab:
    def __init__(self, token: str, timeout_seconds: float):
        self.token = token
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_compose(cls):
        result = compose(
            "config",
            "--format",
            "json",
            capture=True,
        )

        config = json.loads(result.stdout)

        if config["name"] != PROJECT:
            raise ExecutionConflict("unexpected_compose_project")

        payment = config["services"]["payment"]["environment"]
        order = config["services"]["order"]["environment"]

        if (
            payment.get("LAB_ENVIRONMENT") != TARGET_ENVIRONMENT
            or str(payment.get("LAB_MODE")) != "1"
        ):
            raise ExecutionConflict("unexpected_lab_environment")

        token = payment["LAB_TOKEN"]
        timeout_seconds = float(
            order["PAYMENT_TIMEOUT_SECONDS"]
        )

        if timeout_seconds != 3.0:
            raise ExecutionConflict("verification_timeout_mismatch")

        return cls(
            token=token,
            timeout_seconds=timeout_seconds,
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=PAYMENT_URL,
            headers={"X-Lab-Token": self.token},
            timeout=5,
            trust_env=False,
        )

    async def read_faults(self) -> FaultSettings:
        async with self.client() as client:
            response = await client.get("/lab/faults")

            response.raise_for_status()

            if (
                response.headers.get("X-Lab-Environment")
                != TARGET_ENVIRONMENT
            ):
                raise ExecutionConflict(
                    "target_environment_mismatch"
                )

            return FaultSettings.model_validate(
                response.json()
            )

    async def restore_delay(
        self,
        expected_delay_seconds: float,
    ) -> dict:
        async with self.client() as client:
            response = await client.put(
                "/lab/faults/restore-delay",
                json={
                    "expected_delay_seconds":
                        expected_delay_seconds,
                },
            )

            if response.status_code == 409:
                raise ExecutionConflict(
                    "target_state_conflict"
                )

            response.raise_for_status()

            return {
                "status_code": response.status_code,
                "body": response.json(),
            }


    async def post_check(self) -> dict:
        report = await fixed_load(
            ORDER_URL,
            count=LOAD_COUNT,
            concurrency=LOAD_CONCURRENCY,
            interval=LOAD_INTERVAL,
        )

        rows = report["requests"]

        paid_count = sum(
            row["status_code"] == 201
            and row.get("body", {}).get("status") == "PAID"
            for row in rows
        )

        server_errors = sum(
            500 <= row["status_code"] < 600
            for row in rows
        )

        max_duration_ms = max(
            row["duration_ms"]
            for row in rows
        )

        passed = (
            len(rows) == LOAD_COUNT
            and paid_count == LOAD_COUNT
            and server_errors == 0
            and max_duration_ms < MAX_RECOVERY_DURATION_MS
        )

        return {
            "passed": passed,
            "run_id": report["run_id"],
            "timestamp": report["timestamp"],
            "count": report["count"],
            "concurrency": report["concurrency"],
            "status_counts": report["status_counts"],
            "paid_count": paid_count,
            "error_5xx_ratio": server_errors / len(rows),
            "max_duration_ms": max_duration_ms,
            "max_allowed_duration_ms": MAX_RECOVERY_DURATION_MS,
            "requests": rows,
        }


def load_authorized_plan(
    state: RecoveryState,
    store: RecoveryStore,
) -> tuple[ActionPlan, dict]:
    remediation_id = state["remediation_id"]

    task = store.get_task(remediation_id)
    plan = store.get_plan(remediation_id)
    approval = store.get_approval(remediation_id)
    verification = store.get_verification(remediation_id)

    if (
        task is None
        or plan is None
        or approval is None
        or verification is None
    ):
        raise ExecutionConflict("missing_execution_binding")

    if (
        task["incident_id"] != state["incident_id"]
        or plan.remediation_id != remediation_id
        or plan.investigation_id != state["investigation_id"]
        or plan.action_id != state["action_id"]
        or plan.plan_digest != state["plan_digest"]
        or calculate_plan_digest(plan) != plan.plan_digest
    ):
        raise ExecutionConflict("plan_mismatch")

    if (
        approval["approval_id"] != state["approval_id"]
        or approval["decision"] != "approve"
        or state["approval_decision"] != "approve"
        or approval["action_id"] != plan.action_id
        or approval["plan_digest"] != plan.plan_digest
        or approval["verification_id"] != state["verification_id"]
    ):
        raise ExecutionConflict("approval_mismatch")

    if (
        verification["passed"] is not True
        or verification["remediation_id"] != remediation_id
        or verification["verification_id"]
        != approval["verification_id"]
        or verification["action_id"] != plan.action_id
        or verification["plan_digest"] != plan.plan_digest
        or verification["verification_environment"]
        != VERIFY_PROJECT
    ):
        raise ExecutionConflict("verification_mismatch")

    if (
        plan.target_environment != TARGET_ENVIRONMENT
        or plan.action != "restore_payment_baseline"
        or plan.target != "payment"
        or plan.desired_after != FaultSettings()
        or plan.expected_before.decline_payments
        or plan.expected_before.db_hold_seconds != 0
        or plan.expected_before.delay_seconds < 3
    ):
        raise ExecutionConflict("invalid_execution_scope")

    return plan, approval


def execution_update(record: dict) -> dict:
    return {
        "execution_status": record["status"],
        "execution_reason": record["reason"],
        "post_check_passed": (
            record["post_check"]["passed"]
            if record["post_check"] is not None
            else None
        ),
    }


async def run_post_check(
    plan: ActionPlan,
    store: RecoveryStore,
    target: PrimaryLab,
) -> dict:
    action_id = plan.action_id

    current = await target.read_faults()

    if current != plan.desired_after:
        store.update_execution(
            action_id,
            expected_status="confirmed",
            status="needs_review",
            reason="target_changed_before_post_check",
            after=current.model_dump(mode="json"),
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    store.update_execution(
        action_id,
        expected_status="confirmed",
        status="checking",
    )

    try:
        report = await target.post_check()

        final = await target.read_faults()

        passed = (
            report["passed"]
            and final == plan.desired_after
        )

        store.update_execution(
            action_id,
            expected_status="checking",
            status="completed" if passed else "needs_review",
            reason=None if passed else "post_check_failed",
            after=final.model_dump(mode="json"),
            post_check=report,
        )

    except (httpx.HTTPError, ExecutionConflict, ValueError) as exc:
        store.update_execution(
            action_id,
            expected_status="checking",
            status="needs_review",
            reason=type(exc).__name__,
            post_check=(
                report if "report" in locals() else None
            ),
        )

    return execution_update(
        store.get_execution(plan.remediation_id)
    )


async def reconcile_execution(
    plan: ActionPlan,
    store: RecoveryStore,
    target: PrimaryLab,
    response: dict | None = None,
) -> dict:
    action_id = plan.action_id

    try:
        actual = await target.read_faults()

    except (httpx.HTTPError, ExecutionConflict, ValueError) as exc:
        store.update_execution(
            action_id,
            expected_status="dispatching",
            status="needs_review",
            reason=f"target_read_failed:{type(exc).__name__}",
            response=response,
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    if actual != plan.desired_after:
        store.update_execution(
            action_id,
            expected_status="dispatching",
            status="needs_review",
            reason="execution_result_uncertain",
            response=response,
            after=actual.model_dump(mode="json"),
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    store.update_execution(
        action_id,
        expected_status="dispatching",
        status="confirmed",
        reason=(
            "target_confirmed"
            if response and response.get("status_code") == 200
            else "target_already_at_desired_state"
        ),
        response=response,
        after=actual.model_dump(mode="json"),
    )

    return await run_post_check(
        plan,
        store,
        target,
    )


async def execute_live(
    state: RecoveryState,
    store: RecoveryStore,
    target: PrimaryLab,
) -> dict:
    try:
        plan, approval = load_authorized_plan(
            state,
            store,
        )

    except ExecutionConflict as exc:
        return {
            "execution_status": "needs_review",
            "execution_reason": str(exc),
            "post_check_passed": None,
        }

    action_id = plan.action_id

    existing = store.get_execution(
        plan.remediation_id
    )

    if existing is not None:
        if (
            existing["action_id"] != action_id
            or existing["approval_id"] != approval["approval_id"]
            or existing["plan_digest"] != plan.plan_digest
            or existing["verification_id"]
            != approval["verification_id"]
        ):
            raise ExecutionConflict("execution_binding_mismatch")

        status = existing["status"]

        if status in {"completed", "needs_review"}:
            return execution_update(existing)

        if status == "dispatching":
            return await reconcile_execution(
                plan,
                store,
                target,
            )

        if status == "confirmed":
            return await run_post_check(
                plan,
                store,
                target,
            )

        if status == "checking":
            store.update_execution(
                action_id,
                expected_status="checking",
                status="needs_review",
                reason="post_check_interrupted",
            )

            return execution_update(
                store.get_execution(plan.remediation_id)
            )

        if status != "claimed":
            raise ExecutionConflict("unknown_execution_status")

    try:
        current = await target.read_faults()

    except (httpx.HTTPError, ExecutionConflict, ValueError) as exc:
        return {
            "execution_status": "needs_review",
            "execution_reason": f"target_read_failed:{type(exc).__name__}",
            "post_check_passed": None,
        }

    if existing is None:
        claimed = store.claim_execution(
            plan,
            approval,
            current.model_dump(mode="json"),
        )

        if not claimed:
            raise ExecutionConflict("execution_already_claimed")

    if current != plan.expected_before:
        store.update_execution(
            action_id,
            expected_status="claimed",
            status="needs_review",
            reason="target_state_conflict",
            after=current.model_dump(mode="json"),
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    store.update_execution(
        action_id,
        expected_status="claimed",
        status="dispatching",
    )

    try:
        response = await target.restore_delay(
            plan.expected_before.delay_seconds
        )

    except ExecutionConflict as exc:
        store.update_execution(
            action_id,
            expected_status="dispatching",
            status="needs_review",
            reason=str(exc),
            response={"status_code": 409},
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    except httpx.HTTPStatusError as exc:
        store.update_execution(
            action_id,
            expected_status="dispatching",
            status="needs_review",
            reason="target_http_error",
            response={
                "status_code": exc.response.status_code,
            },
        )

        return execution_update(
            store.get_execution(plan.remediation_id)
        )

    except (httpx.RequestError, ValueError) as exc:
        response = {
            "error": type(exc).__name__,
        }

    return await reconcile_execution(
        plan,
        store,
        target,
        response,
    )