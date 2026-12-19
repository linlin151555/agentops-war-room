"""第 13 题。用可控异常测试正式调查路径，不调用外部服务。"""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from langchain_core.messages import AIMessage
from openai import APITimeoutError

from agent.investigation import graph, trajectory, workflow
from agent.scripts.compare_workflows import measure
from agent.storage import EvidenceStore
from agent.tests.fixtures import draft, incident, metric_payload
from evaluation import evaluate


@patch.dict(os.environ, AGENT_MODEL_RETRY_ONCE="1")
class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def simulate(self, stage, *, enabled=True, persistent=False, remaining=110):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        clock = [0.0]
        chooser, report = AsyncMock(), AsyncMock()
        tool = AIMessage(content="", tool_calls=[dict(name="query_metrics", id="one", args={})])
        chooser.ainvoke.side_effect = [tool, AIMessage(content="结束")]
        if stage == "investigator":
            chooser.ainvoke.side_effect = [
                APITimeoutError(request=httpx.Request("POST", "https://example.invalid")),
                tool, AIMessage(content="结束"),
            ]

        async def write(messages, **options):
            if stage == "report" and (persistent or report.ainvoke.await_count == 1):
                clock[0] += 60
                raise TimeoutError()
            clock[0] += 2
            ids = [item["evidence_id"] for item in json.loads(messages[-1].content)["evidence"]]
            return AIMessage(content=json.dumps(draft(*ids)))

        async def execute(event, trace):
            trace.deadline = remaining + (60 if stage == "report" else 0)
            trace.transport = "direct"
            _, state = await workflow.run_investigation(event, trace=trace, persist_report=False)
            return workflow.complete_investigation(store, state, "single")

        report.ainvoke.side_effect = write
        with (patch.dict(os.environ, AGENT_MODEL_RETRY_ONCE=str(int(enabled))),
              patch("agent.scripts.compare_workflows.EvidenceStore", return_value=store),
              patch.object(trajectory, "perf_counter", side_effect=lambda: clock[0]),
              patch.object(graph, "build_agent_model", return_value=chooser),
              patch.object(graph, "build_model", return_value=report),
              patch.dict(graph.TOOL_REGISTRY, {"query_metrics": lambda **kw: metric_payload()})):
            row = await measure(incident(), "single", execute=execute)
        events = trajectory.read_events(store.folder)
        self.assertEqual(row["tool_attempts"], 1)
        self.assertEqual(row["model_rounds"], 2)
        self.assertEqual(len(row["evidence_ids"]), 1)
        self.assertEqual(row["model_calls"], 3 + row["model_retries"])
        if report.ainvoke.await_count == 2:
            self.assertEqual(*report.ainvoke.await_args_list)
        print(stage, row["status"], "calls", row["model_calls"], "retries", row["model_retries"],
              "simulated retry seconds", row["retry_seconds"])
        return row, events

    async def test_report_recovered_vs_default(self):
        before, _ = await self.simulate("report", enabled=False)
        after, _ = await self.simulate("report")
        self.assertEqual((before["stop_reason"], before["model_retries"]), ("report_model_failed", 0))
        self.assertEqual((after["report_status"], after["retry_seconds"]), ("validated", 2))
        self.assertTrue(after["retry_succeeded"])

    async def test_persistent_failure_stops_after_one_retry(self):
        row, _ = await self.simulate("report", persistent=True)
        self.assertEqual((row["stop_reason"], row["retry_seconds"]), ("report_model_failed", 60))
        self.assertFalse(row["retry_succeeded"])

    async def test_insufficient_time(self):
        row, events = await self.simulate("report", remaining=12)
        self.assertEqual((row["model_retries"], row["stop_reason"]), (0, "report_model_failed"))
        self.assertIn("insufficient_time", [e.get("reason") for e in events])

    async def test_decision_recovery_reserves_report_time(self):
        row, events = await self.simulate("investigator", remaining=110)
        self.assertEqual(row["report_status"], "validated")
        retry, = [e for e in events if e["event"] == "model_started" and e["retry"]]
        self.assertEqual(retry["timeout_seconds"], 40)
        self.assertEqual(evaluate.limits("single")["model_retries"], 1)
        self.assertNotIn("model_retries", evaluate.limits("rule"))

    async def test_shared_budget_and_non_retryable_errors(self):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        trace = trajectory.InvestigationTrace(store, "multi", "mcp")
        model = AsyncMock()
        model.ainvoke.side_effect = [ValueError(), asyncio.CancelledError(), TimeoutError(),
                                     AIMessage(content="ok"), TimeoutError()]
        for error in (ValueError, asyncio.CancelledError):
            with self.assertRaises(error):
                await trajectory.invoke_model(model, [], trace=trace, role="metrics")
        await trajectory.invoke_model(model, [], trace=trace, role="metrics")
        with self.assertRaises(TimeoutError):
            await trajectory.invoke_model(model, [], trace=trace, role="report")
        self.assertEqual((trace.model_retries, model.ainvoke.await_count), (1, 5))
