import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage

from agent.investigation.prompts import REPORT_SYSTEM_PROMPT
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
                               "summary": "旧报告的假设", "tool_errors": []})
        path = source.folder / "report.json"
        path.write_bytes(original)
        model = Mock()
        model.invoke.return_value = AIMessage(content=json.dumps(draft(record.evidence_id)))
        output = root / "replay"
        with patch.dict("os.environ", AGENT_REASONING_EFFORT=""):
            self.assertTrue(replay(source, output, model))
        self.assertEqual(model.invoke.call_args.kwargs, {"reasoning_effort": "low"})
        with patch.dict("os.environ", AGENT_REASONING_EFFORT="max"):
            self.assertTrue(replay(source, root / "manual", model, reasoning_effort="high"))
        self.assertEqual(model.invoke.call_args.kwargs, {"reasoning_effort": "high"})
        self.assertEqual(model.invoke.call_count, 2)
        system, message = model.invoke.call_args.args[0]
        self.assertEqual(system.content, REPORT_SYSTEM_PROMPT)
        self.assertNotIn("旧报告的假设", message.content)
        self.assertEqual(json.loads(message.content)["request_facts"]["R1"]["payment_timing"], "missing")
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue((output / source.investigation_id / "report.md").is_file())
