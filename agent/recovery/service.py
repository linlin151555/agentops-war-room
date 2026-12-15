"""恢复任务的启动、审批、后台运行和重启恢复。"""

import asyncio
import logging
from uuid import UUID

from langgraph.types import Command

from agent.recovery.graph import approval_matches
from agent.recovery.store import RecoveryStore
from agent.recovery.verification import calculate_plan_digest


logger = logging.getLogger(__name__)

RUN_TIMEOUT_SECONDS = 180


class RecoveryConflict(Exception):
    """恢复任务状态或审批内容发生冲突。"""


class RecoveryService:
    def __init__(self, store: RecoveryStore, graph):
        self.store = store
        self.graph = graph

        self.tasks: dict[str, asyncio.Task] = {}

        self.lock = asyncio.Lock()
        self.verification_lock = asyncio.Lock()
        self.execution_lock = asyncio.Lock()

    @staticmethod
    def config(remediation_id: str) -> dict:
        return {
            "configurable": {
                "thread_id": remediation_id,
            }
        }

    async def start(
        self,
        incident_id: str,
        request_key: UUID,
    ) -> dict:
        async with self.lock:
            key = str(request_key)

            existing = self.store.find_task_by_key(key)

            if existing is not None:
                if existing["incident_id"] != incident_id:
                    raise RecoveryConflict("REQUEST_KEY_CONFLICT")

                return existing

            task = self.store.create_task(
                incident_id=incident_id,
                request_key=key,
            )

            self._schedule(task["remediation_id"])

            return task

    def _schedule(
        self,
        remediation_id: str,
        approval_id: str | None = None,
        *,
        continue_execution: bool = False,
    ) -> None:
        current = self.tasks.get(remediation_id)

        if current is not None and not current.done():
            return

        task = asyncio.create_task(
            self._run(
                remediation_id,
                approval_id,
                continue_execution=continue_execution,
            ),
            name=remediation_id,
        )

        self.tasks[remediation_id] = task


    async def _run(
        self,
        remediation_id: str,
        approval_id: str | None = None,
        *,
        continue_execution: bool = False,
    ) -> None:
        config = self.config(remediation_id)

        try:
            if approval_id is None and not continue_execution:
                async with self.verification_lock:
                    task = self.store.get_task(remediation_id)

                    self.store.update_task(
                        remediation_id,
                        "running",
                    )

                    initial_state = {
                        "remediation_id": remediation_id,
                        "incident_id": task["incident_id"],
                    }

                    async with asyncio.timeout(360):
                        await self.graph.ainvoke(
                            initial_state,
                            config=config,
                            durability="sync",
                        )

            else:
                async with self.execution_lock:
                    graph_input = (
                        None
                        if continue_execution
                        else Command(
                            resume={
                                "approval_id": approval_id,
                            }
                        )
                    )

                    async with asyncio.timeout(RUN_TIMEOUT_SECONDS):
                        await self.graph.ainvoke(
                            graph_input,
                            config=config,
                            durability="sync",
                        )

            snapshot = await self.graph.aget_state(config)

            self._save_graph_status(
                remediation_id,
                snapshot,
            )

        except TimeoutError:
            self.store.update_task(
                remediation_id,
                "needs_review",
                "execution_timeout",
            )

        except Exception:
            logger.exception(
                "Recovery failed: %s",
                remediation_id,
            )

            self.store.update_task(
                remediation_id,
                "needs_review",
                "execution_error",
            )

        finally:
            self.tasks.pop(remediation_id, None)

    def _save_graph_status(
        self,
        remediation_id: str,
        snapshot,
    ) -> None:
        state = snapshot.values

        if snapshot.interrupts:
            status = "waiting_approval"
            reason = None

        elif state.get("policy_status") == "rejected":
            status = "policy_rejected"
            reason = state.get("rejection_reason")

        elif state.get("verification_passed") is False:
            status = "verification_failed"
            reason = state.get("verification_reason")

        elif state.get("approval_decision") == "reject":
            status = "rejected"
            reason = "approval_rejected"

        elif state.get("approval_decision") == "conflict":
            status = "needs_review"
            reason = "approval_conflict"

        elif state.get("execution_status") == "completed":
            status = "completed"
            reason = "recovery_verified"

        elif state.get("execution_status") == "needs_review":
            status = "needs_review"
            reason = state.get("execution_reason")

        else:
            status = "needs_review"
            reason = "unexpected_graph_state"

        self.store.update_task(
            remediation_id,
            status,
            reason,
        )

    async def list_by_incident(
        self,
        incident_id: str,
    ) -> list[dict]:
        """获取指定事件的恢复任务摘要。"""

        return await asyncio.to_thread(
            self.store.list_tasks_by_incident,
            incident_id,
        )

    async def get(self, remediation_id: str) -> dict:
        task = self.store.get_task(remediation_id)

        if task is None:
            raise KeyError(remediation_id)

        snapshot = await self.graph.aget_state(
            self.config(remediation_id)
        )

        plan = self.store.get_plan(remediation_id)
        verification = self.store.get_verification(remediation_id)
        approval = self.store.get_approval(remediation_id)
        execution = self.store.get_execution(remediation_id)
        events = []
        if execution is not None:
            events = self.store.execution_events(execution["action_id"])

        return {
            **task,

            "thread_id": remediation_id,

            "investigation_id": snapshot.values.get(
                "investigation_id"
            ),

            "evidence_ids": snapshot.values.get(
                "evidence_ids",
                [],
            ),

            "plan": (
                plan.model_dump(mode="json")
                if plan is not None
                else None
            ),

            "verification": verification,
            "approval": approval,
            "execution": execution,
            "execution_events": events,

            "report_ref": snapshot.values.get("report_ref"),

            "post_check_passed": snapshot.values.get("post_check_passed"),

            "pending_approval": (
                snapshot.interrupts[0].value
                if snapshot.interrupts and approval is None
                else None
            ),

            "next_nodes": list(snapshot.next),

            "background_running": (
                remediation_id in self.tasks
            ),
        }

    def _check_binding(
        self,
        remediation_id: str,
        snapshot,
        data: dict,
    ) -> None:
        state = snapshot.values

        plan = self.store.get_plan(remediation_id)

        verification = self.store.get_verification(
            remediation_id
        )

        if plan is None or verification is None:
            raise RecoveryConflict("MISSING_PLAN_OR_VERIFICATION")

        if (
            not snapshot.interrupts
            or snapshot.next != ("wait_for_approval",)
        ):
            raise RecoveryConflict("NOT_WAITING_APPROVAL")

        if (
            plan.remediation_id != remediation_id
            or plan.investigation_id != state["investigation_id"]
            or calculate_plan_digest(plan) != plan.plan_digest
            or plan.plan_digest != data["plan_digest"]
            or plan.action_id != data["action_id"]
        ):
            raise RecoveryConflict("PLAN_CONFLICT")

        if (
            verification["passed"] is not True
            or verification["remediation_id"] != remediation_id
            or verification["action_id"] != plan.action_id
            or verification["plan_digest"] != plan.plan_digest
            or verification["verification_id"]
            != data["verification_id"]
        ):
            raise RecoveryConflict("VERIFICATION_CONFLICT")

        binding = {
            **data,
            "remediation_id": remediation_id,
        }

        if not approval_matches(state, binding):
            raise RecoveryConflict("CHECKPOINT_CONFLICT")

    async def approve(
        self,
        remediation_id: str,
        data: dict,
        actor: str,
    ) -> dict:
        async with self.lock:
            task = self.store.get_task(remediation_id)

            if task is None:
                raise KeyError(remediation_id)

            existing = self.store.get_approval(remediation_id)

            if existing is not None:
                fields = (
                    "decision",
                    "action_id",
                    "verification_id",
                    "plan_digest",
                )

                if any(
                    existing[key] != data[key]
                    for key in fields
                ):
                    raise RecoveryConflict("APPROVAL_CONFLICT")

                return existing

            if task["status"] != "waiting_approval":
                raise RecoveryConflict("NOT_WAITING_APPROVAL")

            snapshot = await self.graph.aget_state(
                self.config(remediation_id)
            )

            self._check_binding(
                remediation_id,
                snapshot,
                data,
            )

            approval = self.store.save_approval(
                remediation_id=remediation_id,
                action_id=data["action_id"],
                verification_id=data["verification_id"],
                plan_digest=data["plan_digest"],
                decision=data["decision"],
                approved_by=actor,
            )

            self._schedule(
                remediation_id,
                approval["approval_id"],
            )

            return approval

    async def restore(self) -> None:
        for task in self.store.unfinished_tasks():
            remediation_id = task["remediation_id"]

            snapshot = await self.graph.aget_state(
                self.config(remediation_id)
            )

            approval = self.store.get_approval(
                remediation_id
            )

            if snapshot.next == ("execute_live",):
                if (
                    approval is None
                    or approval["decision"] != "approve"
                    or snapshot.values.get("approval_id")
                    != approval["approval_id"]
                    or not approval_matches(
                        snapshot.values,
                        approval,
                    )
                ):
                    self.store.update_task(
                        remediation_id,
                        "needs_review",
                        "execution_approval_mismatch",
                    )
                    continue

                self.store.update_task(
                    remediation_id,
                    "resuming",
                )

                self._schedule(
                    remediation_id,
                    continue_execution=True,
                )

                continue

            if snapshot.interrupts:
                if approval is None:
                    self.store.update_task(
                        remediation_id,
                        "waiting_approval",
                    )

                    logger.info(
                        "Restored pending approval: %s",
                        remediation_id,
                    )

                    continue

                try:
                    self._check_binding(
                        remediation_id,
                        snapshot,
                        approval,
                    )

                except RecoveryConflict as exc:
                    self.store.update_task(
                        remediation_id,
                        "needs_review",
                        str(exc),
                    )
                    continue

                self.store.update_task(
                    remediation_id,
                    "resuming",
                )

                self._schedule(
                    remediation_id,
                    approval["approval_id"],
                )

                continue

            if not snapshot.values:
                if task["status"] == "queued":
                    self._schedule(remediation_id)
                else:
                    self.store.update_task(
                        remediation_id,
                        "needs_review",
                        "checkpoint_missing",
                    )

                continue

            if not snapshot.next:
                self._save_graph_status(
                    remediation_id,
                    snapshot,
                )

                continue

            self.store.update_task(
                remediation_id,
                "needs_review",
                "interrupted_during_execution",
            )

    async def close(self) -> None:
        tasks = list(self.tasks.values())

        if tasks:
            await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )