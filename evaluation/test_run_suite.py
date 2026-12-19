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
        self.window = "window"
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
        folder = self.root / self.window / case
        folder.mkdir(parents=True)
        incident = snapshot("cf01")[0].model_copy(update={"symptom": runner.prepare.SYMPTOM})
        data = incident.model_dump(mode="json")
        (folder / "incident.json").write_bytes(runner.json_bytes(data))
        audit = dict(case=runner.prepare.load_cases()[case].model_dump(), status="ready",
                     batch=self.window, payment_timeout_seconds=3,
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

    def test_selected_real_trials_resume_and_compare(self):
        scope = runner.parse_selection(["c03:single:2", "c07:Single:1", "c03:single:2"])
        runner.suite(self.run_dir, False, scope)
        self.process.assert_not_called()
        runner.suite(self.run_dir, True, scope)
        self.assertEqual(self.process.call_count, 2)
        self.assertEqual([call.args[1] for call in self.measure.await_args_list], ["single"] * 2)
        self.assertEqual(sorted(p.name for p in self.root.glob("window/*/comparison/*-*.json")),
                         ["01-single.json", "02-single.json"])
        runner.suite(self.run_dir, True)
        self.assertEqual(self.measure.await_count, 2)
        with self.assertRaisesRegex(RuntimeError, "选测范围"):
            runner.suite(self.run_dir, True, runner.parse_selection(["c03:single:1"]))
        # 模拟另一个独立窗口，保留基线文件。
        self.window = "second"
        new = self.root / "candidate"
        new.mkdir()
        runner.suite(new, True, scope, self.run_dir.name)
        pairs = runner.read(new / "comparison.json")
        self.assertEqual(set(pairs), {"c03/02-single", "c07/01-single"})
        self.assertTrue(all(set(pair) == {"before", "after"} for pair in pairs.values()))

    def test_selected_replay_and_invalid_trials(self):
        for value in ("c07:single:2", "c03:single:0", "f01:multi:3", "bad:single:1", "c03"):
            with self.assertRaises(ValueError):
                runner.parse_selection([value])
        runner.suite(self.run_dir, True, runner.parse_selection(["cf01:multi:1"]))
        self.process.assert_not_called()
        self.assertEqual(self.measure.await_count, 1)
        self.assertEqual(self.measure.await_args.args[1], "multi")

    def test_legacy_budget_is_read_only(self):
        scope = runner.parse_selection(["c03:single:2", "c07:single:1"])
        with patch.object(runner.evaluate, "BUDGET", type(runner.evaluate.BUDGET)(tools=5, rounds=2)):
            runner.suite(self.run_dir, True, scope)
        with self.assertRaisesRegex(RuntimeError, "预算"):
            runner.suite(self.run_dir, True)
        new = self.root / "largerbudget"
        with contextlib.redirect_stdout(io.StringIO()) as preview:
            runner.suite(new, False, scope, self.run_dir.name)
        self.assertIn("最多 10 次模型调用", preview.getvalue())
        self.assertEqual(self.measure.await_count, 2)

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
