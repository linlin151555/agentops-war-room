import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage

from agent.investigation.prompts import (
    REPORT_CONCISE_PROMPT, REPORT_STANDARD_PROMPT, REPORT_SYSTEM_PROMPT, REPORT_TEXT_PROMPT,
)
from agent.investigation.reporting import ReportDraft
from agent.scripts import replay_report
from agent.scripts.replay_report import replay
from agent.storage import EvidenceStore, json_bytes
from agent.tests.fixtures import START, END, draft, incident, log_payload


class ReplayReportTests(unittest.TestCase):
    def test_cli_timeout_is_forwarded_only_to_replay(self):
        for arg, expected in [([], replay_report.MODEL_TIMEOUT_SECONDS),
                              (["--timeout", "125"], 125)]:
            with self.subTest(arg=arg), patch("sys.argv", ["replay_report", "inv", "--execute", *arg]), \
                    patch.object(replay_report, "EvidenceStore"), \
                    patch.object(replay_report, "build_model") as build, \
                    patch.object(replay_report, "replay") as run:
                replay_report.main()
                build.assert_called_once_with(timeout_seconds=expected)
                self.assertEqual(run.call_args.kwargs["timeout_seconds"], expected)

    def test_all_tools_failed_replay_has_no_model_request(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = EvidenceStore(root)
        (source.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": ["query_logs: RuntimeError"],
            "report_status": "fallback", "validation_issue": {"code": "too_short"},
        }))
        model = Mock()
        self.assertTrue(replay(source, root / "output", model))
        model.invoke.assert_not_called()
        folder = root / "output" / source.investigation_id
        result = json.loads((folder / "result.json").read_bytes())
        self.assertEqual(result["baseline"]["validation_issue"]["code"], "too_short")
        self.assertEqual((result["stop_reason"], result["model_calls"]), ("tools_unavailable", 0))
        self.assertEqual(result["status"], "validated")
        self.assertEqual(result["conclusion"], "insufficient_evidence")
        self.assertFalse((folder / "rejected_draft.json").exists())

    @patch("agent.investigation.model.MODEL_NAME", "glm-5.4")
    @patch("agent.investigation.model.MODEL_PROVIDER", "openai")
    def test_format_comparison_isolates_replies_and_preserves_schema_failures(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = EvidenceStore(root / "investigations")
        key = source.investigation_id
        (source.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": [],
        }))
        invalid = dict(draft(), missing_evidence_note="多余字段")
        model = Mock()
        model.invoke.side_effect = [
            AIMessage(content=json.dumps(invalid)), AIMessage(content=json.dumps(draft())),
        ]
        with (patch("sys.argv", ["replay_report", key, "--compare-formats", "--execute"]),
              patch.object(replay_report, "ROOT", root / "investigations"),
              patch.object(replay_report, "build_model", return_value=model),
              self.assertRaises(SystemExit)):
            replay_report.main()
        text, structured = model.invoke.call_args_list
        self.assertEqual(text.args[0][-1].content, structured.args[0][-1].content)
        self.assertEqual(text.args[0][0].content, REPORT_TEXT_PROMPT)
        self.assertNotIn("response_format", text.kwargs)
        self.assertEqual(structured.kwargs["response_format"], {"type": "json_object"})
        schema = json.loads(structured.args[0][0].content.splitlines()[-1])
        self.assertEqual(schema, ReportDraft.model_json_schema())
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["$defs"]["Finding"]["properties"]["evidence_ids"]["minItems"], 1)
        pair = json.loads(next(root.rglob("comparison.json")).read_bytes())[key]
        self.assertEqual(pair["text"]["validation_issue"]["code"], "extra_forbidden")
        self.assertTrue(pair["structured"]["complete"])

    def test_concise_prompt_reduces_generation_targets_without_changing_archive_schema(self):
        schema = json.loads(REPORT_SYSTEM_PROMPT.splitlines()[-1])
        standard = json.loads(REPORT_STANDARD_PROMPT.splitlines()[-1])
        self.assertEqual(standard, ReportDraft.model_json_schema())
        for field, maximum in (("findings", 4), ("hypotheses", 2),
                               ("missing_evidence", 3), ("recommendations", 3)):
            self.assertEqual(schema["properties"][field]["maxItems"], maximum)
            self.assertNotIn("minItems", schema["properties"][field])
        self.assertEqual(schema["$defs"], standard["$defs"])
        self.assertEqual(schema["required"], standard["required"])
        self.assertTrue(ReportDraft.model_validate(draft(*["E1"] * 5)))

    @patch("agent.investigation.model.MODEL_NAME", "glm-5.4")
    @patch("agent.investigation.model.MODEL_PROVIDER", "openai")
    def test_length_comparison_keeps_evidence_and_counts_only_validated_claims(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = EvidenceStore(root / "investigations")
        row = {"event": "request_completed", "status_code": 504}
        store.save(source="loki", kind="logs", service="order", start=START, end=END,
                   query={"service_name": "order"}, payload=log_payload(row),
                   summary="超时", quality="observed", observations={"logs": [row]})
        (store.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": [],
        }))
        model = Mock()
        model.invoke.side_effect = [AIMessage(content=json.dumps(draft(*["E1"] * n))) for n in (5, 1)]
        with (patch("sys.argv", ["replay_report", store.investigation_id, "--compare-length", "--execute"]),
              patch.object(replay_report, "ROOT", root / "investigations"),
              patch.object(replay_report, "build_model", return_value=model)):
            replay_report.main()
        standard, concise = model.invoke.call_args_list
        self.assertEqual(standard.kwargs, concise.kwargs)
        self.assertEqual(standard.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(standard.args[0][1].content, concise.args[0][1].content)
        self.assertEqual(standard.args[0][0].content, REPORT_STANDARD_PROMPT)
        self.assertEqual(concise.args[0][0].content, REPORT_CONCISE_PROMPT)
        pair = json.loads(next(root.rglob("comparison.json")).read_bytes())[store.investigation_id]
        self.assertEqual(pair["standard"]["claims"], 5)
        self.assertEqual(pair["standard"]["over_target"], ["findings"])
        self.assertEqual(pair["concise"]["counts"]["hypotheses"], 0)
        self.assertEqual(pair["concise"]["claims"], 1)
        self.assertFalse(pair["concise"]["over_target"])

    def test_compare_facts_uses_same_evidence_and_concise_schema(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = EvidenceStore(root / "investigations")
        row = dict(event="request_completed", request_id="r1", status_code=504)
        store.save(source="loki", kind="logs", service="order", start=START, end=END,
                   query={"service_name": "order"}, payload=log_payload(row),
                   summary="超时", quality="observed", observations={"logs": [row]})
        (store.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": [],
        }))
        model = Mock()
        model.invoke.return_value = AIMessage(content=json.dumps(draft("E1")))
        with (patch("sys.argv", ["replay_report", store.investigation_id, "--compare-facts", "--execute"]),
              patch.object(replay_report, "ROOT", root / "investigations"),
              patch.object(replay_report, "build_model", return_value=model)):
            replay_report.main()
        before, after = model.invoke.call_args_list
        self.assertEqual(before.kwargs, after.kwargs)
        self.assertEqual(before.args[0][0].content, REPORT_CONCISE_PROMPT)
        self.assertEqual(after.args[0][0].content, REPORT_SYSTEM_PROMPT)
        self.assertEqual(REPORT_SYSTEM_PROMPT.splitlines()[-1], REPORT_CONCISE_PROMPT.splitlines()[-1])
        context = json.loads(after.args[0][1].content)
        self.assertEqual(context.pop("computed_facts")["log_queries"]["E1"]["query_5xx_ratio"], 1)
        self.assertEqual(json.loads(before.args[0][1].content), context)
        pair = json.loads(next(root.rglob("comparison.json")).read_bytes())[store.investigation_id]
        self.assertFalse(pair["concise"]["expand_facts"])
        self.assertTrue(pair["expanded"]["expand_facts"])

    def test_structured_output_still_rejects_empty_citations(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = EvidenceStore(root)
        (source.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": [],
        }))
        proposal = draft("E1")
        proposal["findings"][0]["evidence_ids"] = []
        model = Mock()
        model.invoke.return_value = AIMessage(content=json.dumps(proposal))
        self.assertFalse(replay(source, root / "run", model))
        rejected = json.loads((root / "run" / source.investigation_id / "rejected_draft.json").read_bytes())
        self.assertEqual(rejected["validation_issue"]["code"], "too_short")
        self.assertEqual(rejected["validation_issue"]["path"], "findings[0].evidence_ids")
        self.assertEqual(rejected["draft_text"], json.dumps(proposal))
        model.invoke.assert_called_once()

    def test_timeout_retains_cause_without_logging_message(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = EvidenceStore(root)
        (source.folder / "report.json").write_bytes(json_bytes({
            "incident": incident().model_dump(mode="json"), "tool_errors": []}))
        error = TimeoutError("private data")
        error.__cause__ = ConnectionError("private data")
        model = Mock()
        model.invoke.side_effect = error
        output = root / "failure"
        self.assertFalse(replay(source, output, model, timeout_seconds=180))
        model.invoke.assert_called_once()
        result = json.loads((output / source.investigation_id / "result.json").read_bytes())
        self.assertEqual(result["timeout_seconds"], 180)
        self.assertEqual(result["causes"], ["ConnectionError"])
        self.assertNotIn("private data", str(result))

    @patch("agent.investigation.model.MODEL_NAME", "glm-5.4")
    def test_replay_isolated_from_original_diagnosis(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = EvidenceStore(root)
        row = {"event": "payment_timeout", "request_id": "r1"}
        record = source.save(source="loki", kind="logs", service="order", start=START, end=END,
                             query={"service_name": "order"}, payload=log_payload(row),
                             summary="超时", quality="observed", observations={"logs": [row]})
        original = json_bytes({"incident": incident().model_dump(mode="json"),
                               "report_status": "fallback", "validation_issue": {"code": "foreign_evidence"},
                               "summary": "旧报告的假设", "tool_errors": []})
        path = source.folder / "report.json"
        path.write_bytes(original)
        model = Mock()
        model.invoke.return_value = AIMessage(content=json.dumps(draft("E1")))
        output = root / "replay"
        with patch.dict("os.environ", AGENT_REASONING_EFFORT=""):
            self.assertTrue(replay(source, output, model))
        self.assertEqual(model.invoke.call_args.kwargs, {"reasoning_effort": "low", "response_format": {"type": "json_object"}})
        with patch.dict("os.environ", AGENT_REASONING_EFFORT="max"):
            self.assertTrue(replay(source, root / "manual", model, reasoning_effort="high"))
        self.assertEqual(model.invoke.call_args.kwargs, {"reasoning_effort": "high", "response_format": {"type": "json_object"}})
        self.assertEqual(model.invoke.call_count, 2)
        system, message = model.invoke.call_args.args[0]
        self.assertEqual(system.content, REPORT_SYSTEM_PROMPT)
        self.assertNotIn("旧报告的假设", message.content)
        self.assertNotIn(record.evidence_id, message.content)
        context = json.loads(message.content)
        self.assertEqual(context["evidence"][0]["evidence_id"], "E1")
        self.assertEqual(context["request_facts"]["R1"]["evidence_ids"], ["E1"])
        folder = output / source.investigation_id
        self.assertEqual(json.loads((folder / "evidence_map.json").read_bytes()), {"E1": record.evidence_id})
        self.assertIn(record.evidence_id, (folder / "report.md").read_text(encoding="utf8"))
        self.assertEqual(json.loads(message.content)["request_facts"]["R1"]["payment_timing"], "missing")
        result = json.loads((folder / "result.json").read_bytes())
        self.assertEqual(result["baseline"]["status"], "fallback")
        self.assertEqual(result["baseline"]["validation_issue"]["code"], "foreign_evidence")
        self.assertEqual(result["status"], "validated")
        self.assertNotIn("foreign_evidence", message.content)
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue((output / source.investigation_id / "report.md").is_file())
