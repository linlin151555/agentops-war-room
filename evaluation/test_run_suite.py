"""只模拟环境和模型，真实执行计划、归档、恢复与跳过逻辑。"""
import asyncio
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from evaluation import run_suite as runner
from evaluation.replay import snapshot


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.loops = set()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.run_dir = self.root / "example"
        self.run_dir.mkdir()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner.robustness, "OUTPUT", self.root / "replay"))
        for name in ("freeze", "ready", "start_lab", "build_model", "no_recovery"):
            self.enterContext(patch.object(runner, name))
        self.enterContext(patch.object(runner, "MODEL_MAX_RETRIES", 0))
        self.enterContext(patch.object(runner.evaluate, "MODEL_MAX_RETRIES", 0))
        self.process = self.enterContext(patch.object(runner.subprocess, "Popen", side_effect=self.prepare))
        self.measure = self.enterContext(patch.object(runner.evaluate, "measure", side_effect=self.fake_result))

    def prepare(self, cmd, **kwargs):
        case = cmd[cmd.index("evaluation.prepare") + 1]
        self.assertEqual("--holdout" in cmd, case in {"c04", "c05", "c06"})
        folder = self.root / "window" / case
        folder.mkdir(parents=True)
        incident = snapshot("cf01")[0].model_copy(update={"symptom": runner.prepare.SYMPTOM})
        data = incident.model_dump(mode="json")
        (folder / "incident.json").write_bytes(runner.json_bytes(data))
        audit = dict(case=runner.prepare.load_cases()[case].model_dump(), status="ready",
                     batch="window", payment_timeout_seconds=3,
                     window={"start": incident.start.isoformat(), "end": incident.end.isoformat()})
        (folder / "operator.json").write_bytes(runner.json_bytes(audit))
        proc = MagicMock()
        proc.__enter__.return_value = proc
        proc.stdout = [f"实验目录 {folder}\n", "ready\n"]
        proc.returncode = 0
        return proc

    async def fake_result(self, incident, method, **kwargs):
        self.loops.add(asyncio.get_running_loop())
        return dict(status="failed" if method == "multi" else "completed",
                    stop_reason="report_model_failed" if method == "multi" else "max_tool_calls",
                    tool_attempts=5, model_rounds=0, model_calls=0)

    def test_run_then_resume_preserves_failed_rows(self):
        runner.suite(self.run_dir, False)
        self.process.assert_not_called()
        self.measure.assert_not_called()
        runner.suite(self.run_dir, True)
        self.assertEqual(self.process.call_count, 7)
        self.assertEqual(self.measure.await_count, 69)
        self.assertEqual(len(self.loops), 1)
        self.assertTrue(next(iter(self.loops)).is_closed())
        results = runner.read(self.run_dir / "suite.json")
        self.assertEqual(len(results), 17)
        self.assertEqual(len(results["c01"]["failures"]), 3)
        runner.suite(self.run_dir, True)
        self.assertEqual(self.process.call_count, 7)
        self.assertEqual(self.measure.await_count, 69)

    def test_pending_blocks_new_faults(self):
        (self.run_dir / "pending.json").write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "中断"):
            runner.suite(self.run_dir, True)
        self.process.assert_not_called()

    def test_interrupted_comparison_reuses_ready_window(self):
        self.measure.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            runner.suite(self.run_dir, True)
        with self.assertRaisesRegex(RuntimeError, "未完成"):
            runner.suite(self.run_dir, True)
        self.assertEqual(self.process.call_count, 1)
