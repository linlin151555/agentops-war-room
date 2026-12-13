import asyncio
import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from agent.investigation import workflow
from agent.scripts import compare_workflows, diagnose, fault_acceptance
from agent.storage import EvidenceStore, json_bytes, write_atomic
from agent.tests.fixtures import END, START, draft, incident, metric_payload


def write_result(event, trace):
    store = trace.store
    record = store.save(
        source="prometheus", kind="metrics", service=event.service_name,
        start=event.start, end=event.end, query={"metric": "up"},
        payload=metric_payload("1"), summary="采样", observations={}, quality="observed",
    )
    trace.progress.tool_attempts = 1
    trace.progress.model_rounds = trace.progress.model_calls = 1
    trace.emit("model_result", input_tokens=5, output_tokens=2)
    return {
        "incident": event, "evidence": {record.evidence_id: record}, "tool_errors": [],
        "model_rounds": 1, "model_calls": 1, "tool_attempts": 1, "missing_evidence": [],
        "report_draft": json.dumps(draft(record.evidence_id)),
    }


class ScriptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))

    def test_diagnose_uses_multi_workflow_and_writes_a_report(self):
        store = EvidenceStore(self.root)
        event = incident()

        async def run_multi(scoped_event, *, store, model, trace):
            self.assertIs(scoped_event, event)
            self.assertIs(trace.store, store)
            return store, write_result(event, trace)

        with (
            patch.dict("os.environ", {"AGENT_WORKFLOW": "multi", "AGENT_TOOL_TRANSPORT": "direct"}),
            patch.object(workflow, "build_model"),
            patch.object(workflow, "run_multi_investigation", side_effect=run_multi) as runner,
        ):
            self.assertEqual(diagnose.run_diagnosis(event, store, transport="mcp"), 0)
        runner.assert_awaited_once()
        report = json.loads((store.folder / "report.json").read_bytes())
        self.assertEqual(report["model_calls"], 1)
        first_event = json.loads((store.folder / "events.jsonl").read_bytes().splitlines()[0])
        self.assertEqual((first_event["workflow"], first_event["transport"]), ("multi", "mcp"))

    def test_compare_reuses_the_incident_and_records_both_runs(self):
        event = incident()

        async def run_investigation(scoped_event, *, persist_report, trace):
            self.assertIs(scoped_event, event)
            self.assertFalse(persist_report)
            self.assertEqual(trace.transport, "mcp")
            return trace.store, write_result(event, trace)

        with (
            patch.object(compare_workflows, "EVALUATION_DIR", self.root / "evaluation"),
            patch.object(compare_workflows, "EvidenceStore", side_effect=lambda: EvidenceStore(self.root)),
            patch.object(compare_workflows, "run_investigation", side_effect=run_investigation),
        ):
            self.assertEqual(asyncio.run(compare_workflows.compare(event, case="pool")), 0)
        path, = (self.root / "evaluation").glob("comparison_*.json")
        result = json.loads(path.read_bytes())
        self.assertEqual(result["incident"], event.model_dump(mode="json"))
        self.assertEqual(result["case"], "pool")
        self.assertEqual([run["workflow"] for run in result["runs"]], ["single", "multi"])
        self.assertEqual(len({run["investigation_id"] for run in result["runs"]}), 2)
        for run in result["runs"]:
            self.assertEqual((run["input_tokens"], run["output_tokens"]), (5, 2))
            self.assertEqual((run["verified_reference_count"], run["reference_count"]), (1, 1))
            self.assertTrue((Path(run["investigation_folder"]) / "report.md").is_file())
            self.assertIsNone(run["manual_judgment"])

    def test_compare_preserves_progress_under_a_deadline(self):
        async def run_investigation(event, *, persist_report, trace):
            trace.progress.tool_attempts = 1
            await asyncio.Event().wait()

        with (
            patch.object(compare_workflows, "DEADLINE_SECONDS", 0),
            patch.object(compare_workflows, "EvidenceStore", side_effect=lambda: EvidenceStore(self.root)),
            patch.object(compare_workflows, "run_investigation", new=AsyncMock(side_effect=run_investigation)),
        ):
            result = asyncio.run(compare_workflows.measure(incident(), "multi"))
        self.assertEqual((result["status"], result["stop_reason"]), ("timed_out", "deadline_exceeded"))
        self.assertEqual(result["tool_attempts"], 1)
        self.assertIsNone(result["report_status"])

    def test_fault_prepare_only_recovers_and_records_the_window(self):
        load_report = self.root / "load.json"
        error = fault_acceptance.SCENARIOS["pool"].expected_order_error
        write_atomic(load_report, json_bytes({"requests": [{"body": {"error": {"code": error}}}]}))
        loads = [{"status_counts": {"201": 6}}, {"report": str(load_report)}, {"status_counts": {"201": 3}}]
        with (
            patch.object(fault_acceptance, "EVALUATION_DIR", self.root),
            patch.object(fault_acceptance, "run_lab") as lab,
            patch.object(fault_acceptance, "run_load", side_effect=loads),
            patch.object(fault_acceptance, "run_diagnosis") as run_diagnosis,
            patch.object(fault_acceptance, "now_utc", side_effect=[START, END]),
            patch.object(fault_acceptance.time, "sleep"),
        ):
            self.assertEqual(fault_acceptance.run_case("pool", prepare_only=True), 0)
        self.assertEqual([call.args for call in lab.call_args_list],
                         [("recover",), ("pool", "--seconds", "1"), ("recover",)])
        run_diagnosis.assert_not_called()
        path, = self.root.glob("window_*.json")
        result = json.loads(path.read_bytes())
        self.assertEqual(result["window"], {"start": START.isoformat(), "end": END.isoformat()})
        self.assertEqual(result["observed_order_error_count"], 1)
        self.assertEqual(result["symptom"], fault_acceptance.SCENARIOS["pool"].symptom)

    def test_fault_cli_mode_precedence_applies_to_all_scenarios(self):
        cases = (
            (["all"], None, "single"),
            (["all"], "multi", "multi"),
            (["single", "all"], "multi", "single"),
            (["multi", "all"], "single", "multi"),
        )
        for number, (arguments, env_mode, expected) in enumerate(cases):
            with self.subTest(arguments=arguments, env_mode=env_mode):
                root = self.root / str(number)
                root.mkdir()
                loads = []
                for name, scenario in fault_acceptance.SCENARIOS.items():
                    path = root / f"{name}_load.json"
                    write_atomic(path, json_bytes({
                        "requests": [{"body": {"error": {"code": scenario.expected_order_error}}}],
                    }))
                    loads.extend([
                        {"status_counts": {"201": 6}},
                        {"report": str(path)},
                        {"status_counts": {"201": 3}},
                    ])

                async def run_selected(event, *, store, trace, **options):
                    self.assertEqual((trace.workflow, trace.transport), (expected, "mcp"))
                    return store, write_result(event, trace)

                with (
                    patch.dict(os.environ, {"AGENT_TOOL_TRANSPORT": "direct"}),
                    patch("sys.argv", ["fault_acceptance", *arguments]),
                    patch.object(fault_acceptance, "MODEL_API_KEY", "test-key"),
                    patch.object(fault_acceptance, "EVALUATION_DIR", root / "evaluation"),
                    patch.object(fault_acceptance, "EvidenceStore", side_effect=lambda: EvidenceStore(root)),
                    patch.object(fault_acceptance, "run_lab"),
                    patch.object(fault_acceptance, "run_load", side_effect=loads),
                    patch.object(fault_acceptance, "now_utc", side_effect=[START, END] * 3),
                    patch.object(fault_acceptance.time, "sleep"),
                    patch.object(workflow, "build_model"),
                    patch.object(workflow, "run_single", side_effect=run_selected) as single,
                    patch.object(workflow, "run_multi_investigation", side_effect=run_selected) as multi,
                ):
                    if env_mode is None:
                        os.environ.pop("AGENT_WORKFLOW", None)
                    else:
                        os.environ["AGENT_WORKFLOW"] = env_mode
                    self.assertEqual(fault_acceptance.main(), 0)
                    self.assertEqual(os.environ.get("AGENT_WORKFLOW"), env_mode)

                self.assertEqual((single.await_count, multi.await_count),
                                 (3, 0) if expected == "single" else (0, 3))
                results = [json.loads(path.read_bytes()) for path in (root / "evaluation").glob("*.json")]
                self.assertCountEqual([result["case"] for result in results], fault_acceptance.SCENARIOS)
                self.assertTrue(all(result["workflow"] == expected for result in results))
