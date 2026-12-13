import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx
from langchain_core.messages import AIMessage
from mcp import Client

from agent.investigation import multi_graph, workflow
from agent.mcp_server import build_server
from agent.investigation.multi_evidence import FOLLOWUP_TASK
from agent.investigation.reporting import save_report
from agent.storage import EvidenceStore
from agent.tests.fixtures import END, START, TRACE_ID, draft, incident, log_payload, metric_payload, trace_payload
from agent.investigation.trajectory import InvestigationTrace
from app.observability.queries import EvidenceClient


class MultiGraphTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = EvidenceStore(self.root)
        self.lifecycle = []
        self.requests = []
        self.log_rows = []
        self.log_status = 200
        self.search_ids = []
        self.detail_status = 200
        self.model = Mock(ainvoke=AsyncMock(side_effect=self.write_draft))
        self.model.bind_tools.return_value.ainvoke = AsyncMock(
            return_value=AIMessage(content="", tool_calls=[
                {"name": "query_metrics", "id": "metric", "args": {"metric": "up"}},
            ]),
        )
        self.enterContext(patch.object(multi_graph, "open_mcp_client", self.open_session))
        self.enterContext(patch.object(workflow, "build_model", return_value=self.model))
        self.writer = self.enterContext(patch.object(workflow, "save_report", wraps=save_report))
        self.enterContext(patch(
            "agent.mcp_server.EvidenceClient",
            side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(self.backend)),
        ))

    async def write_draft(self, messages):
        context = json.loads(messages[-1].content)
        ids = [item["evidence_id"] for item in context["evidence"]]
        return AIMessage(content=json.dumps(draft(*ids)))

    @asynccontextmanager
    async def open_session(self, event, store):
        self.assertIs(store, self.store)
        self.assertEqual((event.start, event.end), (START, END))
        self.lifecycle.append("open")
        async with Client(build_server(store, event.start, event.end)) as client:
            yield client
        self.lifecycle.append("closed")

    def backend(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == "/api/v1/query_range":
            self.assertEqual(request.url.params["start"], str(START.timestamp()))
            self.assertEqual(request.url.params["end"], str(END.timestamp()))
            return httpx.Response(200, json=metric_payload("1"))
        if path == "/loki/api/v1/query_range":
            return httpx.Response(self.log_status, json=log_payload(*self.log_rows))
        if path == "/api/search":
            traces = [{"traceID": trace_id} for trace_id in self.search_ids]
            return httpx.Response(200, json={"traces": traces})
        self.assertEqual(path, f"/api/traces/{TRACE_ID}")
        return httpx.Response(self.detail_status, json=trace_payload())

    async def run_graph(self, symptom="检查 Order"):
        event = incident().model_copy(update={"symptom": symptom})
        trace = InvestigationTrace(self.store, "multi", "mcp")
        _, result = await workflow.run_investigation(event, trace=trace)
        report = json.loads((self.store.folder / "report.json").read_bytes())
        events = [
            json.loads(line)
            for line in (self.store.folder / "events.jsonl").read_bytes().splitlines()
        ]
        self.assertEqual(self.lifecycle[-2:], ["open", "closed"])
        self.assertEqual(report["report_status"], "validated")
        self.assertEqual(report["tool_attempts"], result["tool_attempts"])
        self.assertEqual(report["model_calls"], result["model_calls"])
        self.assertEqual(set(report["evidence_links"]), set(result["evidence"]))
        self.assertEqual(events[-1]["event"], "investigation_finished")
        self.assertEqual(sum(event["event"] == "investigation_finished" for event in events), 1)
        return result, report, events

    async def test_metrics_only_joins_with_a_skipped_receipt(self):
        result, report, events = await self.run_graph("只看指标")
        skipped = result["branch_results"][multi_graph.LOGS_TRACES_TASK]
        self.assertEqual((skipped["status"], skipped["tool_attempts"]), ("skipped", 0))
        self.assertEqual([request.url.path for request in self.requests], ["/api/v1/query_range"])
        self.assertEqual(report["model_calls"], 2)
        self.assertEqual([event["task_ids"] for event in events if event["event"] == "aggregate"],
                         [[multi_graph.LOGS_TRACES_TASK, multi_graph.METRICS_TASK]])
        self.model.ainvoke.assert_awaited_once()
        self.writer.assert_called_once()

    async def test_duplicate_evidence_joins_once_in_either_completion_order(self):
        for first, second in (("metrics", "logs_traces"), ("logs_traces", "metrics")):
            with self.subTest(first=first):
                self.store = EvidenceStore(self.root)
                self.model.ainvoke.reset_mock()
                self.writer.reset_mock()
                record = self.store.save(
                    source="prometheus", kind="metrics", service="order", start=START, end=END,
                    query={"metric": "up"}, payload=metric_payload("1"), summary="采样",
                    observations={}, quality="observed",
                )
                ready = asyncio.Event()
                completion_order = []

                async def return_receipt(task_id, expert, task, tools, model):
                    if expert == second:
                        await ready.wait()
                    completion_order.append(expert)
                    if expert == first:
                        ready.set()
                    return {
                        "task_id": task_id, "expert": expert, "status": "ok", "evidence": [record],
                        "tool_attempts": 0, "model_calls": 0, "tool_errors": [], "unresolved": [],
                    }

                with patch.object(multi_graph, "run_expert", return_receipt):
                    result, _, events = await self.run_graph()
                self.assertEqual(completion_order, [first, second])
                self.assertEqual(set(result["branch_results"]),
                                 {multi_graph.METRICS_TASK, multi_graph.LOGS_TRACES_TASK})
                self.assertEqual(list(result["evidence"]), [record.evidence_id])
                self.assertEqual(sum(event["event"] == "aggregate" for event in events), 1)
                self.model.ainvoke.assert_awaited_once()
                self.writer.assert_called_once()

    async def test_logs_503_keeps_metrics_and_reports_the_gap(self):
        self.log_status = 503
        result, report, _ = await self.run_graph()
        self.assertTrue(any(item.kind == "metrics" for item in result["evidence"].values()))
        self.assertTrue(any("query_logs" in error for error in report["tool_errors"]))
        self.assertTrue(any("payment_timeout" in gap for gap in report["missing_evidence"]))

    async def test_trace_failure_preserves_prior_evidence_and_attempts(self):
        self.search_ids = [TRACE_ID]
        self.detail_status = 503
        result, _, events = await self.run_graph()
        receipt = result["branch_results"][multi_graph.LOGS_TRACES_TASK]
        self.assertEqual((receipt["status"], receipt["tool_attempts"]), ("partial", 3))
        self.assertEqual([(item.kind, item.quality) for item in receipt["evidence"]],
                         [("logs", "empty"), ("trace_search", "observed")])
        failed = [event for event in events
                  if event["event"] == "tool_result" and event["status"] == "error"]
        self.assertEqual([event["tool_name"] for event in failed], ["get_trace"])

    async def test_followup_uses_same_session_and_returns_to_aggregate_once(self):
        self.log_rows = [{"event": "payment_timeout", "trace_id": TRACE_ID}]
        result, _, events = await self.run_graph()
        self.assertEqual(self.lifecycle, ["open", "closed"])
        receipt = result["branch_results"][FOLLOWUP_TASK]
        self.assertEqual(receipt["tool_attempts"], 1)
        self.assertEqual(receipt["evidence"][0].service_names, ["payment"])
        self.assertEqual(receipt["evidence"][0].query["metric"], "up")
        self.assertEqual(result["tool_attempts"], 4)
        self.assertEqual([event["next_node"] for event in events if event["event"] == "aggregate"],
                         ["followup", "finish"])
        self.assertCountEqual([request.url.path for request in self.requests],
                              ["/api/v1/query_range", "/api/v1/query_range",
                               "/loki/api/v1/query_range", f"/api/traces/{TRACE_ID}"])
        self.writer.assert_called_once()

    async def test_exhausted_budget_skips_followup_and_saves_report(self):
        self.log_rows = [{"event": "payment_timeout", "trace_id": TRACE_ID}]
        with patch("agent.investigation.multi_evidence.MAX_TOOL_ATTEMPTS", 3):
            result, _, events = await self.run_graph()
        self.assertIsNone(result["followup_plan"])
        self.assertNotIn(FOLLOWUP_TASK, result["branch_results"])
        self.assertEqual(result["tool_attempts"], 3)
        self.assertEqual([event["next_node"] for event in events if event["event"] == "aggregate"],
                         ["finish"])
        self.writer.assert_called_once()
