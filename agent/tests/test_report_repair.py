import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage

from agent.investigation import graph, workflow
from agent.investigation.trajectory import InvestigationTrace, read_events, reserve_report_repair
from agent.storage import EvidenceStore
from agent.tests.fixtures import draft, incident, metric_payload


class ReportRepairTests(unittest.IsolatedAsyncioTestCase):
    async def investigate(self, replacement, *, first="bad JSON", remaining=120):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        self.folder = store.folder
        trace = InvestigationTrace(store, "single", "direct")
        trace.deadline = perf_counter() + remaining
        chooser = AsyncMock()
        chooser.ainvoke.side_effect = [
            AIMessage(content="", tool_calls=[dict(name="query_metrics", args={}, id="test")]),
            AIMessage(content="完成"),
        ]
        model = AsyncMock()
        model.ainvoke.side_effect = [AIMessage(content=first), replacement]
        with (patch.object(graph, "build_agent_model", return_value=chooser),
              patch.object(graph, "build_model", return_value=model),
              patch.dict(graph.TOOL_REGISTRY, {"query_metrics": lambda **kw: metric_payload("1")})):
            await workflow.run_investigation(incident(), trace=trace)
        report = json.loads((self.folder / "report.json").read_bytes())
        self.events = read_events(self.folder)
        self.assertEqual(report["tool_attempts"], 1)
        self.assertEqual(report["model_rounds"], 2)
        self.assertEqual(report["model_calls"], 2 + model.ainvoke.await_count)
        self.assertLessEqual(model.ainvoke.await_count, 2)
        return report

    async def test_repair_rechecks_references_and_archives_both_drafts(self):
        text = json.dumps(draft("E99"))
        report = await self.investigate(AIMessage(content=text))
        self.assertEqual(report["report_repair"]["status"], "rejected")
        self.assertEqual(report["validation_issue"]["code"], "foreign_evidence")
        self.assertEqual(self.events[-1]["stop_reason"], "report_validation_failed")
        initial = json.loads((self.folder / "initial_rejected_draft.json").read_bytes())
        final = json.loads((self.folder / "rejected_draft.json").read_bytes())
        self.assertEqual(initial["validation_issue"]["code"], "json_invalid")
        self.assertEqual(initial["draft_text"], "bad JSON")
        self.assertEqual(final["draft_text"], text)
        self.assertEqual(report["evidence_links"], {})

    async def test_empty_citation_corrected_once(self):
        bad = draft("E1")
        bad["findings"][0]["evidence_ids"] = []
        report = await self.investigate(AIMessage(content=json.dumps(draft("E1"))), first=json.dumps(bad))
        self.assertEqual(report["report_status"], "validated")
        self.assertEqual(report["report_repair"]["initial_issue"]["code"], "too_short")
        self.assertEqual(self.events[-1]["report_repairs"], 1)
        self.assertEqual(self.events[-1]["stop_reason"], "model_finished")
        self.assertEqual(len(report["evidence_links"]), 1)

    @patch.dict(os.environ, AGENT_MODEL_RETRY_ONCE="1")
    async def test_repair_timeout_cannot_trigger_another_retry(self):
        report = await self.investigate(TimeoutError("private"))
        self.assertEqual(report["report_repair"]["status"], "request_failed")
        self.assertEqual(report["validation_issue"]["code"], "json_invalid")
        self.assertEqual(self.events[-1]["model_retries"], 0)
        self.assertNotIn("private", str(self.events))

    async def test_close_to_deadline_keeps_initial_failure(self):
        report = await self.investigate(None, remaining=6)
        self.assertEqual(report["report_repair"]["status"], "skipped")
        self.assertEqual(report["model_calls"], 3)
        self.assertEqual(self.events[-1]["report_repairs"], 0)
        self.assertIn("insufficient_time", [event.get("reason") for event in self.events])

    async def test_reservation_is_shared_and_leaves_time_for_archive(self):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        trace = InvestigationTrace(store, "multi", "mcp")
        trace.deadline = perf_counter() + 22
        issue = {"code": "too_short", "path": "findings[0].evidence_ids"}
        timeout, reason = reserve_report_repair(trace, issue)
        self.assertEqual(reason, "repair")
        self.assertTrue(0 < timeout <= 17)
        self.assertEqual(reserve_report_repair(trace, issue), (0, "budget_exhausted"))
        self.assertEqual(trace.report_repairs, 1)
