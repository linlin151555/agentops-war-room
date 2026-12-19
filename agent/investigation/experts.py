"""阶段 B 的 Metrics 与 Logs/Traces 采证逻辑。"""

import logging
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from mcp import Client, MCPError
from mcp_types import CONNECTION_CLOSED
from openai import OpenAIError

from agent.mcp_client import call_evidence
from agent.investigation.multi_state import BranchResult, ExpertName, PlannedTask
from agent.investigation.projection import model_evidence, model_json
from agent.investigation.selection import ERROR_EVENTS, failure_kind
from agent.schemas import MAX_LOG_ROWS, Evidence, IncidentCreate
from agent.storage import EvidenceStore
from agent.investigation.trajectory import InvestigationTrace, invoke_model, trace_call


logger = logging.getLogger(__name__)

EXPERT_TOOLS = {
    "metrics": {"query_metrics"},
    "logs_traces": {"query_logs", "search_traces", "get_trace"},
}


@dataclass
class InvestigationTools:
    client: Client
    incident: IncidentCreate
    store: EvidenceStore
    disconnected: bool = False
    trace: InvestigationTrace | None = None

    async def call(self, name: str, arguments: dict) -> Evidence:
        try:
            return await call_evidence(
                self.client, name, arguments, incident=self.incident, store=self.store,
            )
        except MCPError as exc:
            if exc.code == CONNECTION_CLOSED:
                self.disconnected = True
            raise


@dataclass
class ExpertRun:
    task_id: str
    expert: ExpertName
    budget: int
    tools: InvestigationTools
    evidence: list[Evidence] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    tool_attempts: int = 0
    model_calls: int = 0

    def trace_fields(self) -> dict[str, str]:
        return {
            "task_id": self.task_id,
            "expert": self.expert,
            "node": "followup" if self.task_id.startswith("followup:") else self.expert,
        }

    async def query(self, name: str, arguments: dict) -> Evidence | None:
        if name not in EXPERT_TOOLS[self.expert]:
            raise ValueError(f"{self.expert} 无权调用 {name}")
        if self.tool_attempts >= self.budget:
            return None
        if self.tools.disconnected:
            self.tool_errors.append(f"{name}: MCP 会话已断开")
            return None

        self.tool_attempts += 1
        trace = self.tools.trace
        if trace is not None:
            trace.progress.tool_attempts += 1
        try:
            with trace_call(trace, "tool", tool_name=name, **self.trace_fields()) as event:
                record = await self.tools.call(name, arguments)
                event.update(
                    status=record.quality, evidence_id=record.evidence_id, raw_ref=record.raw_ref,
                )
        except (MCPError, RuntimeError, ValueError) as exc:
            self.tool_errors.append(f"{name}: {type(exc).__name__}: {exc}")
            return None
        self.evidence.append(record)
        return record

    def receipt(self, *, skipped: bool = False) -> BranchResult:
        status: Literal["ok", "partial", "failed", "skipped"]
        if skipped:
            status = "skipped"
        elif not self.evidence:
            status = "failed"
        elif self.tool_errors:
            status = "partial"
        else:
            status = "ok"
        return {
            "task_id": self.task_id,
            "expert": self.expert,
            "status": status,
            "evidence": self.evidence,
            "tool_attempts": self.tool_attempts,
            "model_calls": self.model_calls,
            "tool_errors": self.tool_errors,
            "unresolved": self.unresolved,
        }


BASE_METRICS = ("up", "errors", "latency_p95")


async def collect_metrics(run: ExpertRun) -> None:
    for metric in BASE_METRICS:
        record = await run.query(
            "query_metrics", {"service_name": run.tools.incident.service_name, "metric": metric},
        )
        if record is None or record.quality == "empty":
            run.unresolved.append(f"没有足够的 {metric} 采样回答指标问题")


def trace_ids(record: Evidence | None, row_key: str) -> list[str]:
    if record is None:
        return []
    return list(dict.fromkeys(
        row["trace_id"]
        for row in record.observations.get(row_key, [])
        if row.get("trace_id")
    ))


def failure_trace_ids(record: Evidence | None) -> list[str]:
    """每种明确异常选一条代表链路，缺少明确事件时再用状态信号。"""
    if record is None:
        return []
    events, statuses = {}, {}
    for row in model_evidence(record)["observations"].get("logs", []):
        kind = failure_kind(row)
        trace_id = row.get("trace_id")
        if kind and trace_id:
            group = events if kind in ERROR_EVENTS else statuses
            group.setdefault(kind, trace_id)
    return list(dict.fromkeys((events or statuses).values()))


async def collect_logs_traces(
    run: ExpertRun,
    task: PlannedTask,
    model: BaseChatModel | None,
) -> None:
    service = run.tools.incident.service_name
    discovery = await run.query("query_logs", {"service_name": service, "limit": MAX_LOG_ROWS})
    if discovery is None or discovery.quality == "empty":
        run.unresolved.append(f"未取得 {service.capitalize()} 业务日志观测")

    candidates = failure_trace_ids(discovery)
    if not candidates and not run.tools.disconnected:
        discovery = await run.query("search_traces", {"service_name": service})
        candidates = trace_ids(discovery, "traces")

    if (
        discovery is not None
        and candidates
        and run.tool_attempts < run.budget
        and not run.tools.disconnected
    ):
        selected = await choose_arguments(
            run, model,
            tool_name="get_trace",
            argument="trace_id",
            values=candidates, fallback=candidates[0],
            role="你是 Logs/Traces 专家。从候选中按优先级选取有代表性的异常 Trace，每次请求一条。",
            context={"question": task["question"], "discovery": model_evidence(discovery)},
        )
        for trace_id in selected:
            detail = await run.query("get_trace", {"trace_id": trace_id})
            if detail is None or detail.quality != "observed":
                run.unresolved.append(f"未取得 Trace {trace_id} 详情")
        return
    run.unresolved.append("未取得 Trace 详情")


async def run_expert(
    task_id: str,
    expert: ExpertName,
    task: PlannedTask | None,
    tools: InvestigationTools,
    model: BaseChatModel | None = None,
) -> BranchResult:
    run = ExpertRun(task_id, expert, task["tool_budget"] if task else 0, tools)
    if task is None:
        return run.receipt(skipped=True)

    if expert == "metrics":
        await collect_metrics(run)
    else:
        await collect_logs_traces(run, task, model)
    return run.receipt()


async def choose_arguments(
    run: ExpertRun,
    model: BaseChatModel | None,
    *,
    tool_name: str,
    argument: str,
    values: list[str],
    fallback: str | None,
    role: str,
    context: dict,
) -> list[str]:
    limit = min(len(values), run.budget - run.tool_attempts)
    if limit <= 0:
        return []
    default = [fallback] if fallback else []
    if model is None or (len(values) == 1 and fallback):
        return default
    role += f"按优先级最多发出 {limit} 个请求，不重复选择。"

    tool = {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": "每个请求只填一个候选值。",
            "parameters": {
                "type": "object",
                "properties": {argument: {"type": "string", "enum": values}},
                "required": [argument],
                "additionalProperties": False,
            },
        },
    }
    calls = []
    invalid_count = 0
    reason = None
    try:
        bound_model = model.bind_tools([tool])
        run.model_calls += 1
        reply = await invoke_model(bound_model, [
            SystemMessage(content=role),
            HumanMessage(content=model_json(context)),
        ], trace=run.tools.trace, role=run.expert, **run.trace_fields())
        calls = getattr(reply, "tool_calls", [])
        invalid_count = len(getattr(reply, "invalid_tool_calls", []))
    except (OpenAIError, TimeoutError, RuntimeError, ValueError) as exc:
        reason = type(exc).__name__

    selected = []
    decisions = []
    for call in calls:
        args = call.get("args")
        value = args.get(argument) if isinstance(args, dict) else None
        if call.get("name") != tool_name:
            status = "wrong_tool"
        elif not isinstance(args, dict) or set(args) != {argument}:
            status = "invalid_args"
        elif not isinstance(value, str) or value not in values:
            status = "invalid_value"
        elif value in selected:
            status = "duplicate"
        elif len(selected) >= limit:
            status = "over_budget"
        else:
            selected.append(value)
            status = "accepted"
        decisions.append(status)

    if not selected and (fallback or reason or calls or invalid_count):
        reason = reason or ("no_valid_calls" if calls or invalid_count else "no_calls")
        selected = default
        logger.warning("%s 模型选择失败（%s），使用规则默认值 %s", tool_name, reason, default)
    if run.tools.trace:
        run.tools.trace.emit(
            "tool_selection", **run.trace_fields(), tool_name=tool_name, limit=limit,
            calls=calls, invalid_count=invalid_count, decisions=decisions,
            selected=selected, fallback_reason=reason,
        )
    return selected
