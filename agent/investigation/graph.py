"""执行单 Agent 的调查循环。"""

import asyncio
import json
import logging
import math
import os
from inspect import signature
from dataclasses import dataclass

import httpx
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from mcp import Client, MCPError

from agent.investigation.budget import MAX_ROUNDS, MAX_TOOLS
from agent.investigation.request_facts import request_facts
from agent.investigation.model import TOOL_REGISTRY, build_agent_model, build_model
from agent.investigation.prompts import REPORT_SYSTEM_PROMPT, build_investigation_messages
from agent.investigation.projection import LOG_FIELDS, model_evidence, model_json, project_span, trace_details
from agent.investigation.report_repair import repair_once
from agent.investigation.reporting import (
    at_log_limit, effective_records, log_scope, number_report_evidence,
    tools_unavailable, tools_unavailable_draft,
)
from agent.schemas import BUSINESS_EVENTS, MAX_LOG_ROWS, Evidence, IncidentCreate, now_utc
from agent.investigation.state import InvestigationProgress, InvestigationState
from agent.storage import EvidenceStore
from app.observability.queries import log_rows, trace_spans
from agent.mcp_client import call_evidence, open_mcp_client
from agent.investigation.trajectory import InvestigationTrace, append_event, invoke_model, trace_call
from agent.investigation.selection import ERROR_EVENTS, failure_kind, normalize_trace_id, trace_summary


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


def project_result(
    name,
    payload,
    service="order",
    failed_ids=(),
    log_limit=50,
):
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
        raw = log_rows(payload)
        rows = [
            pick(row, LOG_FIELDS)
            for row in raw
            if row.get("event") in BUSINESS_EVENTS
            and row.get("path") != "/lab/faults"
        ]
        return {
            "logs": rows[:12], "matched_rows": len(rows),
            "returned_rows": len(raw),
            "upstream_may_be_truncated": len(raw) >= log_limit,
            "display_truncated": len(rows) > 12,
            "possibly_truncated": len(rows) > 12 or len(raw) >= log_limit,
        }, bool(rows)

    if name == "search_traces":
        summary = trace_summary(
            payload,
            service,
            failed_ids,
        )

        # 保持原有本地工具路径的字段命名。
        for row in summary["traces"]:
            row["duration_ms"] = row.pop("durationMs")

        return summary, bool(summary["traces"])

    spans = [project_span(row) for row in trace_spans(payload)]
    return trace_details(spans), bool(spans)


def run_tool(
    call,
    incident,
    known_traces,
    store,
    previous=(),
):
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

    failed_ids = set()

    if name == "search_traces":
        for record in previous:

            if record.kind == "logs":
                visible = model_evidence(record)["observations"]

                for row in visible.get("logs", []):
                    tid = normalize_trace_id(
                        row.get("trace_id")
                    )

                    if tid and failure_kind(row):
                        failed_ids.add(tid)

    observations, observed = project_result(
        name,
        payload,
        service,
        failed_ids,
        log_limit=args.get("limit", 50),
    )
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


def query_key(call: dict, incident: IncidentCreate) -> str:
    """按工具实际使用的窗口和默认参数比较，不改写模型的原始请求。"""
    name = call["name"]
    args = dict(call["args"])
    if name == "get_trace":
        tid = normalize_trace_id(args.get("trace_id"))
        if tid:
            args["trace_id"] = tid
    else:
        args.pop("start", None)
        args.pop("end", None)
        args.setdefault("service_name", incident.service_name)
        if name == "query_metrics":
            args.setdefault("metric", "up")
        elif name == "query_logs":
            args.setdefault("limit", 50)
            for field in ("request_id", "trace_id", "event"):
                args.setdefault(field, None)
    return json.dumps(
        [name, incident.start.isoformat(), incident.end.isoformat(), args],
        sort_keys=True, ensure_ascii=False,
    )


def log_expansion(state: InvestigationState) -> dict | None:
    """只扩大整窗业务查询，已有异常或已尝试最大上限时不重复补查。"""
    records = list(state["evidence"].values())
    for record in records:
        obs = record.observations
        if record.kind == "logs" and (
            any(failure_kind(row) for row in obs.get("logs", []))
            or any(obs.get("event_counts", {}).get(e) for e in ERROR_EVENTS)
            or any(n and str(code) not in ("200", "201")
                   for code, n in obs.get("status_code_counts", {}).items())
        ):
            return None
        if record.kind == "metrics" and (
            (record.query.get("metric", "up") == "up" and obs.get("minimum") == 0)
            or (record.query.get("metric") == "errors" and obs.get("maximum", 0) > 0)
        ):
            return None
        if any(s.get("error_type") or s.get("status_code") == "STATUS_CODE_ERROR"
               or s.get("http_status_code", 0) >= 500 for s in obs.get("spans", [])):
            return None
        if any(t.get("has_error") for t in obs.get("traces", [])):
            return None

    for old in records:
        if not at_log_limit(old) or any(old.query.get(k) for k in ("request_id", "trace_id", "event")):
            continue
        if any(r.kind == "logs" and log_scope(r) == log_scope(old)
               and r.query.get("limit", 50) >= MAX_LOG_ROWS for r in records):
            continue
        call = {"name": "query_logs", "id": f"expand_{old.evidence_id}",
                "args": {"service_name": old.service_names[0], "limit": MAX_LOG_ROWS}}
        key = query_key(call, state["incident"])
        if not any(query_key(c, state["incident"]) == key for m in state["messages"]
                   for c in getattr(m, "tool_calls", [])):
            return call
    return None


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

    report_trace = trace or InvestigationTrace(store, "single", transport)
    report_trace.progress = progress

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
        return await execute_calls(state, state["messages"][-1].tool_calls, "tools")

    async def execute_calls(state: InvestigationState, calls, node):
        evidence = state["evidence"].copy()
        successful = state.get("successful_queries", {}).copy()
        known = state["known_traces"].copy()
        errors = state["tool_errors"].copy()
        attempts = state["tool_attempts"]
        messages = []

        for call in calls:
            name = call["name"]
            key = query_key(call, state["incident"])
            if key in successful:
                record = evidence[successful[key]]
                result = {
                    "reused": True,
                    "evidence_id": record.evidence_id,
                    "quality": record.quality,
                    "hint": "相同查询已成功，沿用之前的证据。请按缺口更换过滤条件或工具，证据足够时结束采证。",
                }
                fields = dict(tool_name=name, tool_call_id=call["id"], evidence_id=record.evidence_id,
                              node="tools", expert="single", quality=record.quality)
                if trace is not None:
                    trace.emit("tool_reused", **fields)
                else:
                    append_event(store, {
                        "timestamp": now_utc().isoformat(), "investigation_id": store.investigation_id,
                        "transport": transport, "event": "tool_reused", **fields,
                    })
            elif attempts >= budget.tools:
                result = {"error": "tool_budget_exhausted"}
                errors.append(f"{name}: tool_budget_exhausted")
            else:
                attempts += 1
                progress.tool_attempts = attempts
                try:
                    with trace_call(
                        trace, "tool", node=node, expert="single",
                        tool_name=name, tool_call_id=call["id"],
                    ) as event:
                        if mcp_client is None:
                            record = await asyncio.to_thread(
                                run_tool,
                                call,
                                state["incident"],
                                known,
                                store,
                                tuple(evidence.values()),
                            )
                        else:
                            record = await run_mcp_tool(
                                call, state["incident"], store, mcp_client
                            )
                        evidence[record.evidence_id] = record
                        result = model_evidence(record)
                        successful[key] = record.evidence_id
                        event.update(
                            status=record.quality,
                            evidence_id=record.evidence_id, raw_ref=record.raw_ref,
                        )
                except (MCPError, ValueError, TypeError, KeyError, RuntimeError, httpx.HTTPError) as exc:
                    result = {"error": type(exc).__name__}
                    errors.append(f"{name}: {type(exc).__name__}")

                if trace is None:
                    record_tool_event(store, transport, call, result)

            if node == "tools":
                messages.append(ToolMessage(
                    content=model_json(result),
                    tool_call_id=call["id"],
                ))

        return {
            "messages": messages,
            "evidence": evidence,
            "successful_queries": successful,
            "known_traces": known,
            "tool_errors": errors,
            "tool_attempts": attempts,
        }

    async def expand_logs(state: InvestigationState):
        update = {}
        while state["tool_attempts"] < budget.tools:
            call = log_expansion(state)
            if not call:
                break
            update = await execute_calls(state, [call], "expand_logs")
            if len(update["tool_errors"]) > len(state["tool_errors"]):
                break
            state = {**state, **update}
        return update

    async def finish(state: InvestigationState):
        if tools_unavailable(state["evidence"], state["tool_errors"]):
            return {"report_draft": tools_unavailable_draft()}
        records = effective_records(state["evidence"].values(), store)
        context = {
            "incident": state["incident"].model_dump(mode="json"),
            "evidence": [model_evidence(item) for item in records],
            "request_facts": request_facts(records),
            "tool_errors": state["tool_errors"],
        }
        evidence_map = number_report_evidence(context)
        messages = [SystemMessage(content=REPORT_SYSTEM_PROMPT), HumanMessage(content=model_json(context))]
        try:
            reply = await invoke_model(report_model, messages, trace=trace, progress=progress,
                                       role="report", node="finish")
        except Exception as exc:
            logger.warning("Report model failed for %s: %s", store.investigation_id, type(exc).__name__)
            return {"report_error": "report_model_failed"}
        return await repair_once(report_model, messages, {
            **state, "report_draft": reply.text, "evidence_map": evidence_map,
        }, report_trace)

    def after_decide(state: InvestigationState):
        return "tools" if state["messages"][-1].tool_calls else "expand_logs"

    def after_tools(state: InvestigationState):
        if state["model_rounds"] >= budget.rounds or state["tool_attempts"] >= budget.tools:
            return "expand_logs"
        return "decide"

    graph = StateGraph(InvestigationState)
    graph.add_node("decide", decide)
    graph.add_node("tools", execute_tools)
    graph.add_node("expand_logs", expand_logs)
    graph.add_node("finish", finish)

    graph.add_edge(START, "decide")
    graph.add_conditional_edges("decide", after_decide, ["tools", "expand_logs"])
    graph.add_conditional_edges("tools", after_tools, ["decide", "expand_logs"])
    graph.add_edge("expand_logs", "finish")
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
