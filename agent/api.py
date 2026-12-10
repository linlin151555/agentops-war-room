"""为单 Agent 调查提供本地 HTTP 接口。"""

import json
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from agent.schemas import Incident, IncidentCreate, StrictModel
from agent.service import InvestigationConflict, InvestigationService
from agent.workflow import WorkflowConfigurationError


class InvestigationStart(StrictModel):
    request_key: UUID


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.investigations = InvestigationService()
    try:
        yield
    finally:
        await app.state.investigations.close()


app = FastAPI(title="AgentOps War Room", lifespan=lifespan)


def service_for(request: Request) -> InvestigationService:
    return request.app.state.investigations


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