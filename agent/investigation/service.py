"""管理事件、调查任务及其生命周期。"""

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from uuid import UUID

from anyio import CancelScope, move_on_after

from agent.schemas import Incident, IncidentCreate, now_utc
from agent.storage import ROOT, EvidenceStore, json_bytes, write_atomic
from agent.investigation.budget import DEADLINE_SECONDS
from agent.investigation.trajectory import InvestigationTrace
from agent.investigation.workflow import complete_investigation, resolve_workflow, run_investigation


logger = logging.getLogger(__name__)
ACTIVE = {"queued", "running"}
SHUTDOWN_GRACE_SECONDS = 8


class InvestigationConflict(Exception):
    """请求编号冲突，或者当前已有调查正在执行。"""


class InvestigationService:
    def __init__(self, root: Path = ROOT.parent):
        self.incident_dir = root / "incidents"
        self.investigation_dir = root / "investigations"
        self.incident_dir.mkdir(parents=True, exist_ok=True)

        self.incidents: dict[str, Incident] = {}
        self.jobs: dict[str, dict] = {}
        self.requests: dict[str, str] = {}
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.cancel_scope: CancelScope | None = None
        self.trace: InvestigationTrace | None = None

        for path in self.incident_dir.glob("inc_*.json"):
            incident = Incident.model_validate_json(path.read_bytes())
            self.incidents[incident.incident_id] = incident

        for path in self.investigation_dir.glob("inv_*/investigation.json"):
            job = json.loads(path.read_bytes())
            job.setdefault("workflow", "single")
            job.setdefault("transport", None)
            job.setdefault("model_calls", None)
            job_id = job["investigation_id"]
            self.jobs[job_id] = job
            self.requests[job["request_key"]] = job_id

            if job["status"] in ACTIVE:
                self._update_job(
                    job_id,
                    status="failed",
                    stop_reason="server_restarted",
                    error="server_restarted",
                    report_available=False,
                )

    def create_incident(self, data: IncidentCreate) -> Incident:
        incident = Incident(**data.model_dump())
        path = self.incident_dir / f"{incident.incident_id}.json"
        write_atomic(path, json_bytes(incident.model_dump(mode="json")))
        self.incidents[incident.incident_id] = incident
        return incident

    def list_incidents(self) -> list[dict]:
        """按创建时间倒序返回事件及其历史调查摘要。"""
        grouped: dict[str, list[dict]] = {}

        for job in self.jobs.values():
            summary = {
                "investigation_id": job["investigation_id"],
                "status": job["status"],
                "workflow": job["workflow"],
                "updated_at": job["updated_at"],
            }

            grouped.setdefault(job["incident_id"], []).append(summary)

        incidents = sorted(
            self.incidents.values(),
            key=lambda incident: incident.created_at,
            reverse=True,
        )

        items = []

        for incident in incidents:
            investigations = grouped.get(incident.incident_id, [])

            investigations.sort(
                key=lambda job: datetime.fromisoformat(job["updated_at"]),
                reverse=True,
            )

            items.append({
                **incident.model_dump(mode="json"),
                "investigations": investigations,
            })

        return items

    def _save_job(self, job: dict) -> None:
        job_id = job["investigation_id"]
        path = self.investigation_dir / job_id / "investigation.json"
        write_atomic(path, json_bytes(job))
        self.jobs[job_id] = job

    def _update_job(self, job_id: str, **changes) -> None:
        self._save_job({
            **self.jobs[job_id],
            **changes,
            "updated_at": now_utc().isoformat(),
        })

    async def start(self, incident_id: str, request_key: UUID) -> dict:
        async with self.lock:
            incident = self.incidents[incident_id]
            key = str(request_key)

            previous_id = self.requests.get(key)
            if previous_id is not None:
                previous = self.jobs[previous_id]
                if previous["incident_id"] != incident_id:
                    raise InvestigationConflict("REQUEST_KEY_CONFLICT")
                return previous

            if self.task is not None and not self.task.done():
                raise InvestigationConflict("INVESTIGATION_BUSY")

            workflow, transport = resolve_workflow()
            store = EvidenceStore(self.investigation_dir)
            trace = InvestigationTrace(store, workflow, transport)
            job_id = store.investigation_id
            job = {
                "investigation_id": job_id,
                "incident_id": incident_id,
                "request_key": key,
                "status": "queued",
                "stop_reason": None,
                "error": None,
                "report_available": False,
                "model_rounds": 0,
                "tool_attempts": 0,
                "updated_at": now_utc().isoformat(),
                "workflow": workflow,
                "transport": transport,
                "model_calls": 0,
            }

            self._save_job(job)
            self.requests[key] = job_id
            self.trace = trace
            self.task = asyncio.create_task(
                self._run(incident, trace), name=job_id
            )
            self.task.add_done_callback(self._observe_task)
            return job

    async def _run(self, incident: Incident, trace: InvestigationTrace) -> None:
        store = trace.store
        job_id = store.investigation_id
        progress = trace.progress
        try:
            self._update_job(job_id, status="running")

            with move_on_after(DEADLINE_SECONDS) as scope:
                self.cancel_scope = scope
                _, state = await run_investigation(
                    incident, store=store, persist_report=False, trace=trace,
                )

            if scope.cancel_called:
                if self.jobs[job_id]["status"] in ACTIVE:
                    self._update_job(
                        job_id, status="timed_out",
                        stop_reason="deadline_exceeded", error="deadline_exceeded",
                        **asdict(progress),
                    )
                elif self.jobs[job_id]["stop_reason"] == "server_shutdown":
                    self._update_job(job_id, **asdict(progress))
                return

            status, reason = complete_investigation(store, state, trace.workflow)
            self._update_job(
                job_id, status=status, stop_reason=reason,
                error=reason if status == "failed" else None, report_available=True,
                model_rounds=state["model_rounds"], tool_attempts=state["tool_attempts"],
                model_calls=state.get("model_calls", progress.model_calls),
            )

        except Exception:
            logger.exception("Investigation failed: %s", job_id)
            if self.jobs[job_id]["status"] in ACTIVE:
                self._update_job(
                    job_id, status="failed", stop_reason="execution_error",
                    error="execution_error", **asdict(progress),
                )

        finally:
            self.cancel_scope = None
            job = self.jobs[job_id]
            if job["status"] not in ACTIVE:
                trace.finish(job["status"], job["stop_reason"])

    def _observe_task(self, task: asyncio.Task) -> None:
        if self.task is task:
            self.task = None
            self.trace = None

        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error("Investigation task failed", exc_info=error)

    async def close(self) -> None:
        task = self.task
        if task is None or task.done():
            return

        job_id = task.get_name()
        trace = self.trace
        try:
            if self.jobs[job_id]["status"] in ACTIVE:
                self._update_job(
                    job_id,
                    status="failed",
                    stop_reason="server_shutdown",
                    error="server_shutdown",
                )
        finally:
            if self.cancel_scope is None:
                task.cancel()
                if trace is not None:
                    trace.finish("failed", "server_shutdown")
            else:
                self.cancel_scope.cancel()

            done, _ = await asyncio.wait(
                {task}, timeout=SHUTDOWN_GRACE_SECONDS
            )
            if not done:
                logger.warning(
                    "Investigation still cleaning up after shutdown: %s", job_id
                )

    def folder_for(self, job_id: str) -> Path:
        return self.investigation_dir / self.jobs[job_id]["investigation_id"]
