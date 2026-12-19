import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from langchain_core.messages import AIMessage, ToolMessage
from mcp import Client

from agent.investigation import graph, workflow
from agent.mcp_server import build_server
from agent.storage import EvidenceStore
from agent.tests.fixtures import END, START, TRACE_ID, draft, incident, log_payload, metric_payload, trace_payload
from agent.investigation.trajectory import InvestigationTrace
from app.observability.queries import EvidenceClient


def tool_call(name, call_id, **args):
    return {"name": name, "id": call_id, "args": args}


class GraphTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = EvidenceStore(Path(directory))
        self.incident = incident()
        self.report_model = AsyncMock()
        self.report_model.ainvoke.side_effect = self.write_draft

    async def write_draft(self, messages, *, reasoning_effort=None, response_format=None):
        evidence = json.loads(messages[-1].content)["evidence"]
        return AIMessage(content=json.dumps(draft(*(item["evidence_id"] for item in evidence))))

    async def run_graph(self, replies, transport="direct"):
        decision_model = AsyncMock()
        decision_model.ainvoke.side_effect = replies
        with patch.object(
            graph, "build_agent_model", return_value=decision_model,
        ), patch.object(graph, "build_model", return_value=self.report_model):
            trace = InvestigationTrace(self.store, "single", transport)
            _, state = await workflow.run_investigation(self.incident, trace=trace)
        self.report_model.ainvoke.assert_awaited_once()
        context = json.loads(self.report_model.ainvoke.await_args.args[0][-1].content)
        self.assertEqual([r["evidence_id"] for r in context["evidence"]], list(state["evidence_map"]))
        self.assertTrue(set(state["evidence_map"].values()).issubset(state["evidence"]))
        return state

    async def test_mcp_rounds_reuse_connection_and_server_archives_each_query_once(self):
        lifecycle = []
        requests = []

        def backend(request):
            requests.append(request)
            if request.url.path == "/api/search":
                self.assertEqual(request.url.params["start"], str(int(START.timestamp())))
                self.assertEqual(request.url.params["end"], str(int(END.timestamp())))
                self.assertIn('resource.service.name = "order"', request.url.params["q"])
                return httpx.Response(200, json={"traces": [{"traceID": TRACE_ID}]})
            self.assertEqual(request.url.path, f"/api/traces/{TRACE_ID}")
            return httpx.Response(200, json=trace_payload())

        @asynccontextmanager
        async def open_connection(scoped_incident, store):
            self.assertEqual(scoped_incident, self.incident)
            self.assertIs(store, self.store)
            lifecycle.append("open")
            async with Client(build_server(store, scoped_incident.start, scoped_incident.end)) as client:
                yield client
            lifecycle.append("closed")

        replies = [
            AIMessage(content="", tool_calls=[
                tool_call("search_traces", "search", start="ignored", end="ignored"),
            ]),
            AIMessage(content="", tool_calls=[
                tool_call("search_traces", "again", service_name="order"),
                tool_call("get_trace", "detail", trace_id=TRACE_ID),
                tool_call("get_trace", "same", trace_id=TRACE_ID.upper()),
            ]),
            AIMessage(content="采证结束"),
        ]
        with patch.object(graph, "open_mcp_client", open_connection), patch(
            "agent.mcp_server.EvidenceClient",
            side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(backend)),
        ), patch.object(self.store, "save", wraps=self.store.save) as save:
            state = await self.run_graph(replies, transport="mcp")
        self.assertEqual(lifecycle, ["open", "closed"])
        self.assertEqual(save.call_count, 2)
        self.assertEqual([request.method for request in requests], ["GET", "GET"])
        self.assertEqual(state["tool_errors"], [])
        self.assertEqual((state["model_rounds"], state["tool_attempts"]), (3, 2))
        self.assertEqual([msg.tool_call_id for msg in state["messages"] if isinstance(msg, ToolMessage)],
                         ["search", "again", "detail", "same"])
        self.assertEqual({record.kind for record in state["evidence"].values()}, {"trace_search", "trace"})
        trace = next(record for record in state["evidence"].values() if record.kind == "trace")
        span = trace.observations["spans"][0]
        self.assertLess(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"]))
        self.assertEqual(span["duration_ms"], 1000)
        report = json.loads((self.store.folder / "report.json").read_bytes())
        self.assertEqual(set(report["evidence_links"]), set(state["evidence"]))
        events = [json.loads(line) for line in (self.store.folder / "events.jsonl").read_bytes().splitlines()]
        self.assertEqual([(event["transport"], event["tool_call_id"])
                          for event in events if event["event"] == "tool_result"],
                         [("mcp", "search"), ("mcp", "detail")])

    async def test_reuse_default_logs_but_execute_changed_filters(self):
        def logs(service_name, start, end, **kwargs):
            return log_payload({"event": "order_created", "request_id": kwargs.get("request_id", "a")})

        with patch.dict(graph.TOOL_REGISTRY, {"query_logs": logs}):
            state = await self.run_graph([
                AIMessage(content="", tool_calls=[tool_call("query_logs", "first")]),
                AIMessage(content="", tool_calls=[
                    tool_call("query_logs", "repeat", start="ignored", service_name="order",
                              event=None, limit=50, trace_id=None, request_id=None),
                    tool_call("query_logs", "larger", limit=100),
                    tool_call("query_logs", "filtered", event="order_created"),
                    tool_call("query_logs", "a", request_id="a"),
                    tool_call("query_logs", "b", request_id="b"),
                    tool_call("query_logs", "other", service_name="payment"),
                ]),
                AIMessage(content="结束"),
            ])
        self.assertEqual(state["tool_attempts"], 6)
        self.assertEqual(state["tool_errors"], [])
        replies = {m.tool_call_id: json.loads(m.content) for m in state["messages"]
                   if isinstance(m, ToolMessage)}
        self.assertEqual(replies["repeat"]["evidence_id"], replies["first"]["evidence_id"])
        self.assertIn("过滤", replies["repeat"]["hint"])
        events = [json.loads(line) for line in (self.store.folder / "events.jsonl").read_bytes().splitlines()]
        self.assertEqual([e["tool_call_id"] for e in events if e["event"] == "tool_reused"], ["repeat"])
        self.assertEqual(sum(e["event"] == "tool_result" for e in events), 6)

    async def test_retry_error_then_reuse_successful_empty_query(self):
        results = iter([RuntimeError("unavailable"), metric_payload()])

        def metrics(service_name, start, end, metric="up"):
            result = next(results, None)
            if isinstance(result, Exception):
                raise result
            return result or metric_payload()

        with patch.dict(graph.TOOL_REGISTRY, {"query_metrics": metrics}):
            state = await self.run_graph([
                AIMessage(content="", tool_calls=[
                    tool_call("query_metrics", "failed"),
                    tool_call("query_metrics", "retry"),
                    tool_call("query_metrics", "repeat", metric="up"),
                ]),
                AIMessage(content="结束"),
            ])
        self.assertEqual(state["tool_attempts"], 2)
        self.assertEqual(state["tool_errors"], ["query_metrics: RuntimeError"])
        replies = [json.loads(m.content) for m in state["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(replies[-1]["quality"], "empty")
        self.assertTrue(replies[-1]["reused"])

    async def test_expand_full_order_query_before_report(self):
        calls = []
        def logs(service_name, start, end, limit=50, **kwargs):
            calls.append((service_name, limit))
            rows = [{"event": "request_completed", "status_code": 200} for _ in range(51)]
            rows[0] = {"request_id": "r1", "event": "request_completed", "status_code": 201}
            rows[1] = {"request_id": "r1", "event": "order_completed", "order_status": "PAID"}
            return log_payload(*rows[:limit])

        with patch.dict(graph.TOOL_REGISTRY, {"query_logs": logs}):
            state = await self.run_graph([
                AIMessage(content="", tool_calls=[tool_call("query_logs", "first", limit=50)]),
                AIMessage(content="结束"),
            ])
        self.assertEqual(calls, [("order", 50), ("order", 100)])
        self.assertEqual((state["tool_attempts"], state["model_rounds"]), (2, 2))
        self.assertEqual(len(state["evidence"]), 2)
        shown = json.loads(self.report_model.ainvoke.await_args.args[0][-1].content)["evidence"]
        self.assertEqual([r["query"]["limit"] for r in shown], [100])

    async def test_no_expansion_after_known_failure(self):
        with patch.dict(graph.TOOL_REGISTRY, {
            "query_logs": lambda **kw: log_payload({"event": "payment_unavailable", "request_id": "r1"}),
        }):
            state = await self.run_graph([
                AIMessage(content="", tool_calls=[tool_call("query_logs", "first", limit=1)]),
                AIMessage(content="结束"),
            ])
        self.assertEqual(state["tool_attempts"], 1)

    async def test_batch_limit_still_replies_to_every_tool_call(self):
        calls = [tool_call("query_logs", f"log-{index}", request_id=f"r{index}")
                 for index in range(graph.MAX_TOOLS + 2)]
        calls.append(tool_call("query_logs", "repeat", request_id="r0"))
        with patch.dict(graph.TOOL_REGISTRY, {
            "query_logs": lambda service_name, start, end, request_id: log_payload(),
        }):
            state = await self.run_graph([AIMessage(content="", tool_calls=calls)])
        replies = [msg for msg in state["messages"] if isinstance(msg, ToolMessage)]
        self.assertEqual([msg.tool_call_id for msg in replies], [call["id"] for call in calls])
        self.assertEqual(state["tool_attempts"], graph.MAX_TOOLS)
        self.assertEqual(len(state["evidence"]), graph.MAX_TOOLS)
        self.assertTrue(json.loads(replies[-1].content)["reused"])
        for msg in replies[-3:-1]:
            self.assertEqual(json.loads(msg.content), {"error": "tool_budget_exhausted"})

    async def test_round_limit_stops_model_requesting_more_tools(self):
        replies = [
            AIMessage(content="", tool_calls=[tool_call("query_metrics", f"metric-{index}")])
            for index in range(graph.MAX_ROUNDS)
        ]
        with patch.dict(graph.TOOL_REGISTRY, {
            "query_metrics": lambda service_name, start, end: metric_payload("1"),
        }):
            state = await self.run_graph(replies)
        self.assertEqual(state["model_rounds"], graph.MAX_ROUNDS)
        self.assertEqual(state["tool_attempts"], 1)

    async def test_tool_error_and_empty_response_have_distinct_receipts(self):
        calls = [
            tool_call("missing_tool", "rejected"),
            tool_call("query_metrics", "empty"),
        ]
        with patch.dict(graph.TOOL_REGISTRY, {
            "query_metrics": lambda service_name, start, end: metric_payload(),
        }):
            state = await self.run_graph([AIMessage(content="", tool_calls=calls), AIMessage(content="结束")])
        receipts = {
            message.tool_call_id: json.loads(message.content)
            for message in state["messages"] if isinstance(message, ToolMessage)
        }
        self.assertEqual(receipts["rejected"], {"error": "ValueError"})
        self.assertEqual(receipts["empty"]["quality"], "empty")
        self.assertEqual(state["tool_errors"], ["missing_tool: ValueError"])
        self.assertEqual(len(state["evidence"]), 1)
