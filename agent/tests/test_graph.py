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
from agent.tests.fixtures import END, START, TRACE_ID, draft, incident, metric_payload, trace_payload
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

    async def write_draft(self, messages):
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
            AIMessage(content="", tool_calls=[tool_call("get_trace", "detail", trace_id=TRACE_ID)]),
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
                         ["search", "detail"])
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

    async def test_batch_limit_still_replies_to_every_tool_call(self):
        calls = [tool_call("query_metrics", f"metric-{index}") for index in range(graph.MAX_TOOLS + 2)]
        with patch.dict(graph.TOOL_REGISTRY, {
            "query_metrics": lambda service_name, start, end: metric_payload("1"),
        }):
            state = await self.run_graph([AIMessage(content="", tool_calls=calls)])
        replies = [msg for msg in state["messages"] if isinstance(msg, ToolMessage)]
        self.assertEqual([msg.tool_call_id for msg in replies], [call["id"] for call in calls])
        self.assertEqual(state["tool_attempts"], graph.MAX_TOOLS)
        self.assertEqual(len(state["evidence"]), 1)
        for msg in replies[-2:]:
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
        self.assertEqual(state["tool_attempts"], graph.MAX_ROUNDS)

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
