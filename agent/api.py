"""为调查与审批恢复提供本地 HTTP 接口。"""

import os
import secrets
import asyncio
import json
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Depends, Header
from fastapi.responses import PlainTextResponse
from pydantic import Field

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent.schemas import Incident, IncidentCreate, StrictModel, IncidentListResponse
from agent.investigation.service import InvestigationConflict, InvestigationService
from agent.investigation.workflow import WorkflowConfigurationError
from agent.investigation.trajectory import read_events
from agent.recovery.actions import TARGET_ENVIRONMENT
from agent.recovery.graph import build_recovery_graph
from agent.recovery.service import RecoveryConflict, RecoveryService
from agent.recovery.store import RecoveryStore
from agent.recovery.execution import PrimaryLab
from agent.knowledge.embeddings import EmbeddingError
from agent.knowledge.index import KnowledgeIndexError
from agent.knowledge.rag import ask_runbooks
from agent.knowledge.schemas import KnowledgeAnswer, KnowledgeRequest, SearchResult
from agent.knowledge.search import search_runbooks


class InvestigationStart(StrictModel):
    request_key: UUID

class RemediationStart(StrictModel):
    request_key: UUID

class ApprovalRequest(StrictModel):
    decision: Literal["approve", "reject"]

    action_id: str = Field(
        pattern=r"^act_[0-9a-f]{32}$"
    )

    verification_id: str = Field(
        pattern=r"^ver_[0-9a-f]{32}$"
    )

    plan_digest: str = Field(
        pattern=r"^[0-9a-f]{64}$"
    )


def recovery_actor(
    token: str | None = Header(
        default=None,
        alias="X-War-Room-Token",
    ),
) -> str:
    expected = os.getenv("WAR_ROOM_TOKEN")
    actor = os.getenv("WAR_ROOM_ACTOR")

    if not expected or not actor:
        raise HTTPException(
            status_code=503,
            detail="RECOVERY_AUTH_NOT_CONFIGURED",
        )

    if token is None or not secrets.compare_digest(
        token.encode("utf-8"),
        expected.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="INVALID_RECOVERY_TOKEN",
        )

    return actor


@asynccontextmanager
async def lifespan(app: FastAPI):
    investigations = InvestigationService()
    app.state.investigations = investigations
    app.state.recovery = None
    try:
        mode = os.getenv("WAR_ROOM_MODE", "disabled").strip().lower()
        if mode == "disabled":
            yield
            return
        if mode != TARGET_ENVIRONMENT:
            raise ValueError("WAR_ROOM_MODE 必须是 disabled 或 lab-primary")
        if not os.getenv("WAR_ROOM_TOKEN") or not os.getenv("WAR_ROOM_ACTOR"):
            raise ValueError("真实恢复模式需要配置审批身份")

        target = PrimaryLab.from_compose()
        directory = investigations.incident_dir.parent / "recovery"
        store = RecoveryStore(directory / "live_recovery.sqlite")
        async with AsyncSqliteSaver.from_conn_string(
            str(directory / "live_checkpoints.sqlite")
        ) as checkpointer:
            graph = build_recovery_graph(
                checkpointer, store, target=target, investigations=investigations
            )
            recovery = RecoveryService(store, graph)
            app.state.recovery = recovery
            try:
                await recovery.restore()
                yield
            finally:
                await recovery.close()
    finally:
        await investigations.close()


app = FastAPI(title="AgentOps War Room", lifespan=lifespan)


def service_for(request: Request) -> InvestigationService:
    return request.app.state.investigations


def recovery_for(request: Request) -> RecoveryService:
    recovery = request.app.state.recovery
    if recovery is None:
        raise HTTPException(status_code=503, detail="RECOVERY_DISABLED")
    return recovery


def find_job(service: InvestigationService, job_id: str) -> dict:
    job = service.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="INVESTIGATION_NOT_FOUND")
    return job


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/incidents", status_code=201, response_model=Incident)
async def create_incident(data: IncidentCreate, request: Request):
    return service_for(request).create_incident(data)


@app.get("/incidents", response_model=IncidentListResponse)
async def list_incidents(request: Request):
    return {"items": service_for(request).list_incidents()}


@app.get("/incidents/{incident_id}", response_model=Incident)
async def get_incident(incident_id: str, request: Request):
    incident = service_for(request).incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="INCIDENT_NOT_FOUND")
    return incident


@app.post("/incidents/{incident_id}/investigations", status_code=202)
async def start_investigation(
    incident_id: str, data: InvestigationStart, request: Request
):
    try:
        return await service_for(request).start(incident_id, data.request_key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="INCIDENT_NOT_FOUND") from exc
    except InvestigationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkflowConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/investigations/{job_id}")
async def get_investigation(job_id: str, request: Request):
    return find_job(service_for(request), job_id)


@app.get("/investigations/{job_id}/events")
async def get_events(job_id: str, request: Request) -> list[dict]:
    """获取指定调查的完整执行轨迹。"""
    service = service_for(request)
    find_job(service, job_id)

    folder = service.folder_for(job_id)

    return read_events(folder)


@app.get("/investigations/{job_id}/evidence")
async def get_evidence(job_id: str, request: Request):
    service = service_for(request)
    find_job(service, job_id)
    path = service.folder_for(job_id) / "evidence.json"
    return json.loads(path.read_bytes())


@app.get("/investigations/{job_id}/report")
async def get_report(
    job_id: str,
    request: Request,
    format: Literal["json", "markdown"] = "json",
):
    service = service_for(request)
    job = find_job(service, job_id)

    if not job["report_available"]:
        raise HTTPException(status_code=409, detail="REPORT_NOT_AVAILABLE")

    folder = service.folder_for(job_id)
    if format == "markdown":
        return PlainTextResponse(
            (folder / "report.md").read_text(encoding="utf-8"),
            media_type="text/markdown",
        )

    return json.loads((folder / "report.json").read_bytes())


@app.get("/recovery/status")
async def recovery_status(request: Request, actor: str = Depends(recovery_actor)):
    recovery_for(request)
    return {"mode": TARGET_ENVIRONMENT}


@app.get("/incidents/{incident_id}/remediations")
async def list_remediations(
    incident_id: str,
    request: Request,
    actor: str = Depends(recovery_actor),
) -> dict[str, list[dict]]:
    """查询指定事件的历史恢复任务。"""

    recovery = recovery_for(request)
    investigations = service_for(request)

    if incident_id not in investigations.incidents:
        raise HTTPException(
            status_code=404,
            detail="INCIDENT_NOT_FOUND",
        )

    items = await recovery.list_by_incident(incident_id)

    return {"items": items}


@app.post("/incidents/{incident_id}/remediations", status_code=202,)
async def start_remediation(
    incident_id: str,
    data: RemediationStart,
    request: Request,
    actor: str = Depends(recovery_actor),
):
    investigations = service_for(request)

    if incident_id not in investigations.incidents:
        raise HTTPException(
            status_code=404,
            detail="INCIDENT_NOT_FOUND",
        )

    try:
        return await recovery_for(request).start(
            incident_id,
            data.request_key,
        )

    except RecoveryConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@app.get("/remediations/{remediation_id}")
async def get_remediation(
    remediation_id: str,
    request: Request,
    actor: str = Depends(recovery_actor),
):
    try:
        return await recovery_for(request).get(
            remediation_id
        )

    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail="REMEDIATION_NOT_FOUND",
        ) from exc


@app.post("/remediations/{remediation_id}/approval", status_code=202,)
async def approve_remediation(
    remediation_id: str,
    data: ApprovalRequest,
    request: Request,
    actor: str = Depends(recovery_actor),
):
    try:
        return await recovery_for(request).approve(
            remediation_id,
            data.model_dump(),
            actor,
        )

    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail="REMEDIATION_NOT_FOUND",
        ) from exc

    except RecoveryConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@app.post("/knowledge/search", response_model=SearchResult)
async def search_knowledge(data: KnowledgeRequest):
    """只读检索运维手册，不调用聊天模型。"""

    try:
        return await asyncio.to_thread(
            search_runbooks,
            data.query,
            data.top_k,
        )

    except KnowledgeIndexError as exc:
        raise HTTPException(
            status_code=503,
            detail="KNOWLEDGE_INDEX_UNAVAILABLE",
        ) from exc

    except EmbeddingError as exc:
        raise HTTPException(
            status_code=503,
            detail="EMBEDDING_UNAVAILABLE",
        ) from exc


@app.post("/knowledge/ask", response_model=KnowledgeAnswer)
async def ask_knowledge(data: KnowledgeRequest):
    """使用运维手册生成带引用的知识回答。"""

    try:
        return await ask_runbooks(
            query=data.query,
            top_k=data.top_k,
        )

    except KnowledgeIndexError as exc:
        raise HTTPException(
            status_code=503,
            detail="KNOWLEDGE_INDEX_UNAVAILABLE",
        ) from exc

    except EmbeddingError as exc:
        raise HTTPException(
            status_code=503,
            detail="EMBEDDING_UNAVAILABLE",
        ) from exc