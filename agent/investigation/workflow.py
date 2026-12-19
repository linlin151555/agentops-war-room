"""CLI 与 API 共用的调查工作流入口。"""

import asyncio
import os

from agent.investigation.graph import DEFAULT_BUDGET, SingleBudget, run_investigation as run_single
from agent.investigation.model import build_model
from agent.investigation.multi_evidence import MAX_TOOL_ATTEMPTS
from agent.investigation.multi_graph import run_multi_investigation
from agent.investigation.reporting import save_report, tools_unavailable
from agent.schemas import IncidentCreate
from agent.storage import EvidenceStore
from agent.investigation.trajectory import InvestigationTrace


class WorkflowConfigurationError(ValueError):
    pass


def resolve_workflow(
    *,
    workflow: str | None = None,
    transport: str | None = None,
    default_transport: str = "direct",
):
    if workflow is None:
        workflow = os.getenv("AGENT_WORKFLOW", "single")
    workflow = workflow.strip().lower()
    if workflow not in {"single", "multi"}:
        raise WorkflowConfigurationError("AGENT_WORKFLOW 必须是 single 或 multi")

    default = "mcp" if workflow == "multi" else default_transport
    value = transport if transport is not None else os.getenv("AGENT_TOOL_TRANSPORT", default)
    value = value.strip().lower()
    if value not in {"direct", "mcp"}:
        raise WorkflowConfigurationError("AGENT_TOOL_TRANSPORT 必须是 direct 或 mcp")
    if workflow == "multi" and value != "mcp":
        raise WorkflowConfigurationError("multi 需要 MCP，请设置 AGENT_TOOL_TRANSPORT=mcp")
    return workflow, value


def complete_investigation(store: EvidenceStore, state: dict, workflow: str, *,
                           budget: SingleBudget = DEFAULT_BUDGET):
    report = save_report(
        store, state,
        extra_missing=state.get("missing_evidence", ()),
        model_calls=state.get("model_calls"),
    )
    if state.get("report_error"):
        return "failed", state["report_error"]
    if report["report_status"] == "fallback":
        return "failed", "report_validation_failed"
    if tools_unavailable(state["evidence"], state["tool_errors"]):
        return "failed", "tools_unavailable"

    tool_limit = MAX_TOOL_ATTEMPTS if workflow == "multi" else budget.tools
    if state["tool_attempts"] >= tool_limit:
        return "completed", "max_tool_calls"
    if workflow == "single" and state["model_rounds"] >= budget.rounds:
        return "completed", "max_rounds"
    if state["tool_errors"]:
        return "completed", "partial_tool_failure"
    return "completed", "model_finished"


async def run_investigation(
    incident: IncidentCreate,
    *,
    store: EvidenceStore | None = None,
    persist_report: bool = True,
    budget: SingleBudget = DEFAULT_BUDGET,
    trace: InvestigationTrace | None = None,
):
    if trace is None:
        workflow, transport = resolve_workflow()
        store = store if store is not None else EvidenceStore()
        trace = InvestigationTrace(store, workflow, transport)
    elif store is None:
        store = trace.store
    elif store is not trace.store:
        raise ValueError("调查轨迹和归档必须使用同一个 EvidenceStore")

    trace.emit("investigation_started")
    try:
        if trace.workflow == "multi":
            _, state = await run_multi_investigation(
                incident, store=store, model=build_model(), trace=trace,
            )
        else:
            _, state = await run_single(
                incident, store=store, transport=trace.transport, trace=trace, budget=budget,
            )

        if persist_report:
            status, reason = complete_investigation(store, state, trace.workflow, budget=budget)
            trace.finish(status, reason)
        return store, state
    except asyncio.CancelledError:
        if persist_report:
            trace.finish("failed", "cancelled")
        raise
    except Exception:
        if persist_report:
            trace.finish("failed", "execution_error")
        raise
