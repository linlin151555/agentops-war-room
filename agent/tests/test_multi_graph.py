import asyncio
import os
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
        self.payment_rows = []
        self.details = {}
        self.detail = trace_payload()
        self.log_status = 200
        self.search_ids = []
        self.detail_status = 200
        self.model = Mock(ainvoke=AsyncMock(side_effect=self.write_draft))
        self.model.bind_tools.return_value.ainvoke = AsyncMock(
            return_value=AIMessage(content="", tool_calls=[
                {"name": "select_metrics", "id": "metric", "args": {"plan": "requests"}},
            ]),
        )
        self.enterContext(patch.object(multi_graph, "open_mcp_client", self.open_session))
        self.enterContext(patch.object(workflow, "build_model", return_value=self.model))
        self.writer = self.enterContext(patch.object(workflow, "save_report", wraps=save_report))
        self.enterContext(patch(
            "agent.mcp_server.EvidenceClient",
            side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(self.backend)),
        ))

    async def write_draft(self, messages, *, reasoning_effort=None, response_format=None):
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
            query = request.url.params["query"]
            rows = self.payment_rows if 'service_name="payment"' in query else self.log_rows
            for key in ("request_id", "trace_id", "event"):
                marker = f" | {key}="
                if marker in query:
                    value = json.loads(query.split(marker)[1].split(" | ")[0])
                    rows = [row for row in rows if row.get(key) == value]
            return httpx.Response(self.log_status, json=log_payload(*rows[:int(request.url.params["limit"])]))
        if path == "/api/search":
            traces = [{"traceID": trace_id} for trace_id in self.search_ids]
            return httpx.Response(200, json={"traces": traces})
        if path in self.details:
            return httpx.Response(200, json=self.details[path])
        self.assertEqual(path, f"/api/traces/{TRACE_ID}")
        return httpx.Response(self.detail_status, json=self.detail)

    async def run_graph(self, symptom="检查 Order", service="order"):
        event = incident().model_copy(update={"symptom": symptom, "service_name": service})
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

    @patch.dict(os.environ, AGENT_MODEL_RETRY_ONCE="1")
    async def test_report_timeout_reuses_evidence_and_writes_once(self):
        async def recover(messages, **options):
            if self.model.ainvoke.await_count == 1:
                raise TimeoutError()
            return await self.write_draft(messages, **options)

        self.model.ainvoke.side_effect = recover
        result, report, events = await self.run_graph("只看指标")
        self.assertEqual((result["model_rounds"], report["model_calls"]), (0, 2))
        self.assertEqual(len(self.requests), 3)
        first, second = self.model.ainvoke.await_args_list
        self.assertEqual(first, second)
        self.assertEqual(events[-1]["model_retries"], 1)
        self.writer.assert_called_once()

    async def test_metrics_only_joins_with_a_skipped_receipt(self):
        result, report, events = await self.run_graph("只看指标")
        skipped = result["branch_results"][multi_graph.LOGS_TRACES_TASK]
        self.assertEqual((skipped["status"], skipped["tool_attempts"]), ("skipped", 0))
        self.assertEqual([request.url.path for request in self.requests], ["/api/v1/query_range"] * 3)
        self.assertEqual(report["model_calls"], 1)
        self.model.bind_tools.assert_not_called()
        self.assertEqual([r.query["metric"] for r in result["evidence"].values()],
                         ["up", "errors", "latency_p95"])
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

    async def test_order_discovers_failures_after_normal_requests(self):
        for event in ("payment_unavailable", "payment_db_pool_timeout", "payment_timeout"):
            with self.subTest(event=event):
                self.store = EvidenceStore(self.root)
                self.log_rows = [
                    {"event": "request_completed", "status_code": 201, "trace_id": "b" * 32}
                    for _ in range(21)
                ] + [{"event": event, "trace_id": TRACE_ID}]
                result, _, _ = await self.run_graph()
                logs, detail = result["branch_results"][multi_graph.LOGS_TRACES_TASK]["evidence"]
                self.assertEqual(logs.observations["event_counts"].get(event, 0), 1)
                self.assertIsNone(logs.query["event"])
                self.assertEqual(detail.query["trace_id"], TRACE_ID)
                self.assertIn(FOLLOWUP_TASK, result["branch_results"])

    async def test_normal_logs_do_not_block_trace_search(self):
        self.log_rows = [{"event": "request_completed", "status_code": 201, "trace_id": "b" * 32}]
        self.search_ids = [TRACE_ID]
        result, _, _ = await self.run_graph()
        records = result["branch_results"][multi_graph.LOGS_TRACES_TASK]["evidence"]
        self.assertEqual([r.kind for r in records], ["logs", "trace_search", "trace"])
        self.assertNotIn(FOLLOWUP_TASK, result["branch_results"])

    async def test_logs_503_keeps_metrics_and_reports_the_gap(self):
        self.log_status = 503
        result, report, _ = await self.run_graph()
        self.assertTrue(any(item.kind == "metrics" for item in result["evidence"].values()))
        self.assertTrue(any("query_logs" in error for error in report["tool_errors"]))
        self.assertTrue(any("Order 业务日志" in gap for gap in report["missing_evidence"]))

    async def test_shared_budget_allows_two_decisions_and_seven_tools(self):
        self.search_ids = [TRACE_ID, "b" * 32]

        async def choose(messages, *, reasoning_effort=None):
            if "补查方案" in messages[0].content:
                name, args = "select_metrics", {"plan": "requests"}
            else:
                self.assertIn("Logs/Traces", messages[0].content)
                name, args = "get_trace", {"trace_id": TRACE_ID}
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

        self.model.bind_tools.return_value.ainvoke.side_effect = choose
        result, report, events = await self.run_graph()
        self.assertEqual((result["tool_attempts"], result["model_rounds"]), (7, 2))
        self.assertEqual(report["model_calls"], 3)
        self.assertEqual(sum(e["event"] == "tool_result" for e in events), 7)
        self.assertEqual(len(self.requests), 7)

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
        self.log_rows = [{"event": "payment_unavailable", "trace_id": TRACE_ID}]
        result, _, events = await self.run_graph()
        self.assertEqual(self.lifecycle, ["open", "closed"])
        receipt = result["branch_results"][FOLLOWUP_TASK]
        self.assertEqual(receipt["tool_attempts"], 1)
        self.assertEqual(receipt["evidence"][0].service_names, ["payment"])
        self.assertEqual(receipt["evidence"][0].query["metric"], "up")
        self.assertEqual(result["tool_attempts"], 6)
        context = json.loads(self.model.ainvoke.await_args.args[0][-1].content)
        aliases = result["evidence_map"]
        self.assertEqual(list(aliases), [f"E{i}" for i in range(1, 7)])
        self.assertEqual({e["evidence_id"] for e in context["evidence"]}, set(aliases))
        self.assertTrue(context["associations"])
        self.assertFalse(any(key in json.dumps(context) for key in result["evidence"]))
        self.assertEqual(aliases[context["followup_plan"]["evidence_id"]],
                         result["followup_plan"]["evidence_id"])
        self.assertEqual([event["next_node"] for event in events if event["event"] == "aggregate"],
                         ["followup", "finish"])
        self.assertCountEqual([request.url.path for request in self.requests],
                              ["/api/v1/query_range"] * 4 + [
                               "/loki/api/v1/query_range", f"/api/traces/{TRACE_ID}"])
        self.writer.assert_called_once()

    async def test_pool_followup_matches_only_selected_trace(self):
        self.log_rows = [{"event": "payment_db_pool_timeout", "trace_id": TRACE_ID}]
        self.payment_rows = [
            {"event": "db_pool_wait_timeout", "trace_id": "b" * 32},
            {"event": "db_pool_wait_timeout", "trace_id": TRACE_ID},
        ]
        self.model.bind_tools.return_value.ainvoke.return_value = AIMessage(content="", tool_calls=[
            {"name": "select_metrics", "id": str(i), "args": {"plan": metric}}
            for i, metric in enumerate(["pool_timeouts", "pool_in_use"])
        ])
        result, _, events = await self.run_graph()
        choice = next(e for e in events if e["event"] == "tool_selection")
        self.assertEqual(choice["decisions"], ["accepted", "over_budget"])
        extra, = result["branch_results"][multi_graph.EXTRA_METRICS_TASK]["evidence"]
        self.assertEqual((extra.service_names, extra.query["metric"]), (["payment"], "pool_timeouts"))
        receipt = result["branch_results"][FOLLOWUP_TASK]
        record, = receipt["evidence"]
        self.assertEqual(record.kind, "logs")
        self.assertEqual(record.service_names, ["payment"])
        self.assertEqual(record.query["event"], "db_pool_wait_timeout")
        self.assertEqual(record.query["trace_id"], TRACE_ID)
        self.assertEqual(record.observations["logs"], [self.payment_rows[1]])
        self.assertEqual((receipt["tool_attempts"], result["tool_attempts"]), (1, 7))

    async def test_trace_without_order_logs_can_trigger_payment_check(self):
        self.search_ids = [TRACE_ID]
        span = self.detail["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        span["attributes"] = [{"key": "http.status_code", "value": {"intValue": "503"}}]
        result, _, _ = await self.run_graph()
        receipt = result["branch_results"][FOLLOWUP_TASK]
        record, = receipt["evidence"]
        self.assertEqual(record.service_names, ["payment"])
        self.assertEqual(record.query["trace_id"], TRACE_ID)
        self.assertEqual(record.quality, "empty")
        self.assertTrue(receipt["unresolved"])

    async def test_timeout_followup_uses_request_id_without_trace(self):
        self.log_rows = [{"event": "payment_timeout", "request_id": "req-1"}]
        self.payment_rows = [{"event": "payment_completed", "request_id": "req-1"}]
        result, _, _ = await self.run_graph()
        record, = result["branch_results"][FOLLOWUP_TASK]["evidence"]
        self.assertEqual(record.query["request_id"], "req-1")
        self.assertEqual(record.observations["event_counts"], {"payment_completed": 1})

    async def test_exhausted_budget_skips_followup_and_saves_report(self):
        self.log_rows = [{"event": "payment_timeout", "trace_id": TRACE_ID}]
        with patch("agent.investigation.multi_evidence.MAX_TOOL_ATTEMPTS", 5):
            result, _, events = await self.run_graph()
        self.assertIsNone(result["followup_plan"])
        self.assertNotIn(FOLLOWUP_TASK, result["branch_results"])
        self.assertEqual(result["tool_attempts"], 5)
        self.assertEqual([event["next_node"] for event in events if event["event"] == "aggregate"],
                         ["finish"])
        self.writer.assert_called_once()

    async def test_payment_logs_include_non_pool_failures(self):
        resource = self.detail["resourceSpans"][0]
        resource["resource"]["attributes"][0]["value"]["stringValue"] = "payment"
        resource["scopeSpans"][0]["spans"][0]["name"] = "POST /payments"
        self.payment_rows = [
            {"event": "request_completed", "status_code": 200, "trace_id": "b" * 32},
            {"event": "request_completed", "status_code": 503, "trace_id": TRACE_ID},
        ]
        result, _, _ = await self.run_graph(service="payment")
        logs, detail = result["branch_results"][multi_graph.LOGS_TRACES_TASK]["evidence"]
        self.assertIsNone(logs.query["event"])
        self.assertEqual(detail.query["trace_id"], TRACE_ID)

    async def test_second_trace_can_trigger_followup_after_mixed_calls(self):
        second = "b" * 32
        self.log_rows = [
            {"event": "request_completed", "status_code": 503, "trace_id": TRACE_ID},
            {"event": "request_completed", "status_code": 504, "trace_id": second},
        ]
        payload = trace_payload()
        span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        span["attributes"] = [{"key": "http.status_code", "value": {"intValue": "504"}}]
        self.details[f"/api/traces/{second}"] = payload
        self.model.bind_tools.return_value.ainvoke.return_value = AIMessage(content="", tool_calls=[
            {"name": "get_trace", "id": str(i), "args": {"trace_id": value}}
            for i, value in enumerate(["c" * 32, TRACE_ID, TRACE_ID, second])
        ])
        result, _, events = await self.run_graph()
        choice = next(e for e in events if e["event"] == "tool_selection")
        self.assertEqual(choice["decisions"], ["invalid_value", "accepted", "duplicate", "accepted"])
        self.assertEqual(choice["selected"], [TRACE_ID, second])
        self.assertEqual(result["followup_plan"]["match_value"], second)
        self.assertEqual(result["tool_attempts"], 7)

    async def test_multiple_supplements_use_remaining_budget(self):
        self.model.bind_tools.return_value.ainvoke.return_value = AIMessage(content="", tool_calls=[
            {"name": "select_metrics", "id": str(i), "args": {"plan": value}}
            for i, value in enumerate(["up", "requests", "requests", "pool_in_use", "pool_timeouts"])
        ])
        result, _, events = await self.run_graph(service="payment")
        choice = next(e for e in events if e["event"] == "tool_selection")
        self.assertEqual(choice["decisions"],
                         ["invalid_value", "accepted", "duplicate", "accepted", "over_budget"])
        extra = result["branch_results"][multi_graph.EXTRA_METRICS_TASK]["evidence"]
        self.assertEqual([e.query["metric"] for e in extra], ["requests", "pool_in_use"])
        self.assertEqual(result["tool_attempts"], 7)

    async def test_invalid_trace_choices_fall_back_to_first_candidate(self):
        self.search_ids = [TRACE_ID, "b" * 32]
        self.model.bind_tools.return_value.ainvoke.return_value = AIMessage(content="", tool_calls=[
            {"name": "other", "id": "1", "args": {"trace_id": "b" * 32}},
            {"name": "get_trace", "id": "2", "args": {"trace_id": TRACE_ID, "extra": True}},
        ])
        result, _, events = await self.run_graph("只查调用链")
        choice = next(e for e in events if e["event"] == "tool_selection")
        self.assertEqual(choice["decisions"], ["wrong_tool", "invalid_args"])
        self.assertEqual(choice["fallback_reason"], "no_valid_calls")
        self.assertEqual(choice["selected"], [TRACE_ID])
        self.assertEqual(result["tool_attempts"], 3)

    async def test_optional_supplement_can_decline_without_fallback(self):
        self.model.bind_tools.return_value.ainvoke.return_value = AIMessage(content="无需补查")
        result, _, events = await self.run_graph()
        choice = next(e for e in events if e["event"] == "tool_selection")
        self.assertIsNone(choice["fallback_reason"])
        self.assertEqual(choice["selected"], [])
        self.assertEqual(result["tool_attempts"], 5)
        self.assertFalse(any("extra_metrics" in gap for gap in result["missing_evidence"]))

    async def test_invalid_draft_repaired_without_repeating_collection(self):
        bad = dict(draft("E1"), missing_evidence_note=None)
        self.model.ainvoke.side_effect = [
            AIMessage(content=json.dumps(bad)),
            AIMessage(content=json.dumps(draft("E1", "E2", "E3"))),
        ]
        result, report, events = await self.run_graph("只看指标")
        self.assertEqual((result["model_rounds"], report["model_calls"]), (0, 2))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(report["report_repair"]["status"], "accepted")
        self.assertEqual(events[-1]["report_repairs"], 1)
        self.assertEqual(events[-1]["model_retries"], 0)
        first, second = self.model.ainvoke.await_args_list
        self.assertEqual(first.args[0][1], second.args[0][1])
        feedback = json.loads(second.args[0][-1].content)
        self.assertEqual(feedback["allowed_evidence_ids"], ["E1", "E2", "E3"])
        self.assertEqual(feedback["path"], "missing_evidence_note")
        self.assertEqual(feedback["error_code"], "extra_forbidden")
        self.assertEqual(json.loads(feedback["draft"]), bad)
        self.writer.assert_called_once()
