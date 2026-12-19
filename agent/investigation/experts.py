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


async def collect_metrics(
    run: ExpertRun,
    task: PlannedTask,
    model: BaseChatModel | None,
) -> None:
    incident = run.tools.incident
    metric = await choose_argument(
        run, model,
        tool_name="query_metrics",
        argument="metric",
        values=["up", "errors", "latency_p95"],
        role="你是 Metrics 专家。按调查问题选一个指标。up 表示抓取状态，"
             "errors 表示每秒错误请求数，latency_p95 表示 p95 延迟（秒）。",
        context={"incident": incident.model_dump(mode="json"), "question": task["question"]},
    )
    record = await run.query(
        "query_metrics", {"service_name": incident.service_name, "metric": metric},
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
    if service == "order":
        query = {"service_name": service, "limit": MAX_LOG_ROWS}
        description = "Order 业务日志"
    else:
        query = {"service_name": service, "event": "db_pool_wait_timeout", "limit": 20}
        description = "db_pool_wait_timeout 日志"
    discovery = await run.query("query_logs", query)
    if discovery is None or discovery.quality == "empty":
        run.unresolved.append(f"未取得 {description}观测")

    candidates = (
        failure_trace_ids(discovery) if service == "order" else trace_ids(discovery, "logs")
    )
    if not candidates and not run.tools.disconnected:
        discovery = await run.query("search_traces", {"service_name": service})
        candidates = trace_ids(discovery, "traces")

    if (
        discovery is not None
        and candidates
        and run.tool_attempts < run.budget
        and not run.tools.disconnected
    ):
        trace_id = await choose_argument(
            run, model,
            tool_name="get_trace",
            argument="trace_id",
            values=candidates,
            role="你是 Logs/Traces 专家。只从本次发现的候选中选一条 Trace。",
            context={"question": task["question"], "discovery": model_evidence(discovery)},
        )
        detail = await run.query("get_trace", {"trace_id": trace_id})
        if detail is not None and detail.quality == "observed":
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
        await collect_metrics(run, task, model)
    else:
        await collect_logs_traces(run, task, model)
    return run.receipt()


async def choose_argument(
    run: ExpertRun,
    model: BaseChatModel | None,
    *,
    tool_name: str,
    argument: str,
    values: list[str],
    role: str,
    context: dict,
) -> str:
    if model is None or len(values) == 1:
        return values[0]

    tool = {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": "从候选值中选择一个，发起本次采证请求。",
            "parameters": {
                "type": "object",
                "properties": {argument: {"type": "string", "enum": values}},
                "required": [argument],
                "additionalProperties": False,
            },
        },
    }
    try:
        bound_model = model.bind_tools([tool])
        run.model_calls += 1
        reply = await invoke_model(bound_model, [
            SystemMessage(content=role),
            HumanMessage(content=model_json(context)),
        ], trace=run.tools.trace, role=run.expert, **run.trace_fields())
    except (OpenAIError, TimeoutError, RuntimeError, ValueError) as exc:
        logger.warning("%s 模型选择失败，使用规则默认值：%s", tool_name, type(exc).__name__)
        return values[0]

    calls = getattr(reply, "tool_calls", [])
    if len(calls) != 1:
        invalid_count = len(getattr(reply, "invalid_tool_calls", []))
        reason = f"期望 1 个工具请求，解析得到 {len(calls)} 个，解析失败 {invalid_count} 个"
    else:
        call = calls[0]
        args = call["args"]
        if call["name"] != tool_name:
            reason = "工具名不匹配"
        elif set(args) != {argument}:
            reason = f"收到参数字段 {sorted(args)}，只允许 {argument}"
        elif args[argument] not in values:
            reason = f"{argument} 的值不在候选列表中"
        else:
            return args[argument]

    logger.warning(
        "%s 模型工具请求未通过校验（%s），使用规则默认值 %s",
        tool_name, reason, values[0],
    )
    return values[0]
