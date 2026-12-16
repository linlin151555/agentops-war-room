"""执行单 Agent 的调查循环。"""

import asyncio
import logging
import math
import os
import re
from inspect import signature
from dataclasses import dataclass

import httpx
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from mcp import Client, MCPError

from agent.investigation.model import TOOL_REGISTRY, build_agent_model, build_model
from agent.investigation.prompts import REPORT_SYSTEM_PROMPT, build_investigation_messages
from agent.investigation.projection import LOG_FIELDS, MAX_TRACE_CANDIDATES, SPAN_FIELDS, model_evidence, model_json
from agent.investigation.reporting import save_report
from agent.schemas import BUSINESS_EVENTS, Evidence, IncidentCreate, now_utc
from agent.investigation.state import InvestigationProgress, InvestigationState
from agent.storage import EvidenceStore
from app.observability.queries import log_rows, trace_spans
from agent.mcp_client import call_evidence, open_mcp_client
from agent.investigation.trajectory import InvestigationTrace, append_event, invoke_model, trace_call


MAX_ROUNDS = 4
MAX_TOOLS = 8
@dataclass(frozen=True)
class SingleBudget:
    tools: int = MAX_TOOLS
    rounds: int = MAX_ROUNDS

    def __post_init__(self):
        if type(self.tools) is not int or type(self.rounds) is not int:
            raise ValueError("预算必须为整数")
        if not (1 <= self.tools <= MAX_TOOLS and 1 <= self.rounds <= MAX_ROUNDS):
            raise ValueError("单 Agent 预算超出范围")

DEFAULT_BUDGET = SingleBudget()

logger = logging.getLogger(__name__)

TOOL_TYPES = {
    "query_metrics": ("prometheus", "metrics"),
    "query_logs": ("loki", "logs"),
    "search_traces": ("tempo", "trace_search"),
    "get_trace": ("tempo", "trace"),
}

def pick(row, fields):
    return {key: row[key] for key in fields if key in row}


def normalize_trace_id(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{1,32}", value):
        if int(value, 16):
            return value.zfill(32)
    return None


def project_result(name, payload):
    """返回简要观测数据，以及查询是否查到了可用数据。"""

    if name == "query_metrics":
        numbers = []
        for series in payload["data"]["result"]:
            for _, raw_value in series["values"]:
                value = float(raw_value)
                if math.isfinite(value):
                    numbers.append(value)

        stats = {"sample_count": len(numbers)}
        if numbers:
            stats.update(minimum=min(numbers), maximum=max(numbers))
        return stats, bool(numbers)

    if name == "query_logs":
        rows = [
            pick(row, LOG_FIELDS)
            for row in log_rows(payload)
            if row.get("event") in BUSINESS_EVENTS
            and row.get("path") != "/lab/faults"
        ]
        return {
            "logs": rows[:12], "matched_rows": len(rows),
            "possibly_truncated": len(rows) > 12,
        }, bool(rows)

    if name == "search_traces":
        rows = []
        for row in payload.get("traces", []):
            trace_id = normalize_trace_id(row.get("traceID"))
            if trace_id:
                rows.append({
                    "trace_id": trace_id,
                    "duration_ms": row.get("durationMs"),
                })
        return {
            "traces": rows[:MAX_TRACE_CANDIDATES], "candidate_count": len(rows),
            "possibly_truncated": len(rows) > MAX_TRACE_CANDIDATES,
        }, bool(rows)

    spans = [pick(row, SPAN_FIELDS) for row in trace_spans(payload)]
    return {
        "spans": spans[:20], "span_count": len(spans),
        "possibly_truncated": len(spans) > 20,
    }, bool(spans)


def run_tool(call, incident, known_traces, store):
    name = call["name"]
    if name not in TOOL_REGISTRY:
        raise ValueError("未知工具")

    args = dict(call["args"])

    if name == "get_trace":
        trace_id = normalize_trace_id(args.get("trace_id"))
        if trace_id not in known_traces:
            raise ValueError("这个 Trace ID 未在本次调查中发现")
        service = known_traces[trace_id]
        args["trace_id"] = trace_id
    else:
        service = args.setdefault("service_name", incident.service_name)

        # 查询范围由程序固定，使用 Incident 中已经校验的时间窗。
        args.update(start=incident.start, end=incident.end)

    tool = TOOL_REGISTRY[name]
    signature(tool).bind(**args)
    payload = tool(**args)

    observations, observed = project_result(name, payload)
    source, kind = TOOL_TYPES[name]
    record = store.save(
        source=source,
        kind=kind,
        service=service,
        start=incident.start,
        end=incident.end,
        query={key: value for key, value in args.items()
               if key not in {"start", "end"}},
        payload=payload,
        summary=f"{name} ({service})",
        observations=observations,
        quality="observed" if observed else "empty",
    )

    visible = model_evidence(record)["observations"]
    for row in visible.get("logs", []) + visible.get("traces", []):
        trace_id = normalize_trace_id(row.get("trace_id"))
        if trace_id:
            known_traces[trace_id] = service

    return record


async def run_mcp_tool(
    call: dict,
    incident: IncidentCreate,
    store: EvidenceStore,
    client: Client,
) -> Evidence:
    """把模型的工具调用转换为本次调查的 MCP 调用。"""
    name = call["name"]
    if name not in TOOL_REGISTRY:
        raise ValueError("未知工具")

    args = dict(call["args"])
    if name == "get_trace":
        args = {"trace_id": args["trace_id"]}
    else:
        args.pop("start", None)
        args.pop("end", None)
        args.setdefault("service_name", incident.service_name)

    return await call_evidence(
        client,
        name,
        args,
        incident=incident,
        store=store,
    )


def record_tool_event(store, transport, call, result):
    event = {
        "timestamp": now_utc().isoformat(),
        "investigation_id": store.investigation_id,
        "event": "tool_result",
        "transport": transport,
        "tool_name": call["name"],
        "tool_call_id": call["id"],
    }
    if "error" in result:
        event.update(status="error", error_code=result["error"])
    else:
        event.update(status=result["quality"], evidence_id=result["evidence_id"])

    append_event(store, event)


def build_graph(
    store, agent_model, report_model, *,
    mcp_client: Client | None = None,
    budget: SingleBudget = DEFAULT_BUDGET,
    progress: InvestigationProgress | None = None,
    trace: InvestigationTrace | None = None,
):
    transport = "mcp" if mcp_client is not None else "direct"
    if trace is not None:
        progress = trace.progress
    elif progress is None:
        progress = InvestigationProgress()

    async def decide(state: InvestigationState):
        reply = await invoke_model(
            agent_model, state["messages"], trace=trace, progress=progress,
            role="investigator", node="decide",
        )
        return {
            "messages": [reply],
            "model_rounds": progress.model_rounds,
        }

    async def execute_tools(state: InvestigationState):
        evidence = state["evidence"].copy()
        known = state["known_traces"].copy()
        errors = state["tool_errors"].copy()
        attempts = state["tool_attempts"]
        messages = []

        for call in state["messages"][-1].tool_calls:
            name = call["name"]
            if attempts >= budget.tools:
                result = {"error": "tool_budget_exhausted"}
                errors.append(f"{name}: tool_budget_exhausted")
            else:
                attempts += 1
                progress.tool_attempts = attempts
                try:
                    with trace_call(
                        trace, "tool", node="tools", expert="single",
                        tool_name=name, tool_call_id=call["id"],
                    ) as event:
                        if mcp_client is None:
                            record = await asyncio.to_thread(
                                run_tool, call, state["incident"], known, store
                            )
                        else:
                            record = await run_mcp_tool(
                                call, state["incident"], store, mcp_client
                            )
                        evidence[record.evidence_id] = record
                        result = model_evidence(record)
                        event.update(
                            status=record.quality,
                            evidence_id=record.evidence_id, raw_ref=record.raw_ref,
                        )
                except (MCPError, ValueError, TypeError, KeyError, RuntimeError, httpx.HTTPError) as exc:
                    result = {"error": type(exc).__name__}
                    errors.append(f"{name}: {type(exc).__name__}")

                if trace is None:
                    record_tool_event(store, transport, call, result)

            messages.append(ToolMessage(
                content=model_json(result),
                tool_call_id=call["id"],
            ))

        return {
            "messages": messages,
            "evidence": evidence,
            "known_traces": known,
            "tool_errors": errors,
            "tool_attempts": attempts,
        }

    async def finish(state: InvestigationState):
        context = {
            "incident": state["incident"].model_dump(mode="json"),
            "evidence": [model_evidence(item) for item in state["evidence"].values()],
            "tool_errors": state["tool_errors"],
        }
        try:
            reply = await invoke_model(report_model, [
                SystemMessage(content=REPORT_SYSTEM_PROMPT),
                HumanMessage(content=model_json(context)),
            ], trace=trace, progress=progress, role="report", node="finish")
        except Exception as exc:
            logger.warning("Report model failed for %s: %s", store.investigation_id, type(exc).__name__)
            return {"report_error": "report_model_failed"}
        return {"report_draft": reply.text}

    def after_decide(state: InvestigationState):
        return "tools" if state["messages"][-1].tool_calls else "finish"

    def after_tools(state: InvestigationState):
        if state["model_rounds"] >= budget.rounds or state["tool_attempts"] >= budget.tools:
            return "finish"
        return "decide"

    graph = StateGraph(InvestigationState)
    graph.add_node("decide", decide)
    graph.add_node("tools", execute_tools)
    graph.add_node("finish", finish)

    graph.add_edge(START, "decide")
    graph.add_conditional_edges("decide", after_decide, ["tools", "finish"])
    graph.add_conditional_edges("tools", after_tools, ["decide", "finish"])
    graph.add_edge("finish", END)

    return graph.compile()


async def run_investigation(
    incident: IncidentCreate,
    *,
    store: EvidenceStore | None = None,
    progress: InvestigationProgress | None = None,
    trace: InvestigationTrace | None = None,
    transport: str | None = None,
    budget: SingleBudget = DEFAULT_BUDGET,
):
    if transport is None:
        transport = os.getenv("AGENT_TOOL_TRANSPORT", "direct").strip().lower()
    if transport not in {"direct", "mcp"}:
        raise ValueError("AGENT_TOOL_TRANSPORT 必须是 direct 或 mcp")

    if store is None:
        store = EvidenceStore()

    if trace is not None:
        progress = trace.progress
    elif progress is None:
        progress = InvestigationProgress()

    agent_model = build_agent_model()
    report_model = build_model()
    initial_state: InvestigationState = {
        "incident": incident,
        "messages": build_investigation_messages(incident),
        "evidence": {},
        "known_traces": {},
        "tool_errors": [],
        "model_rounds": 0,
        "tool_attempts": 0,
        "report_draft": "",
    }

    if transport == "mcp":
        async with open_mcp_client(incident, store) as client:
            graph = build_graph(store, agent_model, report_model, mcp_client=client,
                                progress=progress, trace=trace, budget=budget)
            result = await graph.ainvoke(initial_state)
    else:
        graph = build_graph(store, agent_model, report_model, progress=progress,
                            trace=trace, budget=budget)
        result = await graph.ainvoke(initial_state)

    result["model_calls"] = progress.model_calls
    return store, result


if __name__ == "__main__":
    from datetime import timedelta

    from agent.schemas import now_utc

    end = now_utc()
    incident = IncidentCreate(
        service_name="order",
        start=end - timedelta(minutes=5),
        end=end,
        symptom="请查询 Order 的 up 指标，看看这段时间是否有抓取失败。",
    )

    store, result = asyncio.run(run_investigation(incident))

    print("调查目录", store.folder)
    print("证据编号", list(result["evidence"]))
    print("工具错误", result["tool_errors"])
    print("JSON 报告", store.folder / "report.json")
    print("Markdown 报告", store.folder / "report.md")
