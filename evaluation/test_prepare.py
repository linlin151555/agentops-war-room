"""Offline checks for the B2 preparation module. All external effects are mocked."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from evaluation import prepare


class PreparationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cases = prepare.load_cases()
        self.case = self.cases["c01"]
        self.enterContext(patch.object(prepare, "OUTPUT", self.root))
        self.enterContext(patch.object(prepare, "time", SimpleNamespace(sleep=lambda _: None)))
        self.enterContext(patch.object(prepare, "compose", side_effect=lambda _, s, p, **kw:
                                       SimpleNamespace(stdout=f"127.0.0.1:{p}")))
        target = self.enterContext(patch.object(prepare.PrimaryLab, "from_compose")).return_value
        target.timeout_seconds = 3
        target.read_faults = AsyncMock(return_value=prepare.FaultSettings())
        self.target = target
        self.lab = self.enterContext(patch.object(prepare, "run_lab"))
        self.load = self.enterContext(patch.object(prepare, "run_load", side_effect=self.orders))
        self.logs = self.enterContext(patch.object(prepare, "verify_logs", new_callable=AsyncMock))
        self.logs.return_value = ["2-0"]
        self.reproduce = True

    def orders(self, count, concurrency, interval):
        batch = self.load.call_count
        rows = []
        for i in range(count):
            row = {"request_id": f"{batch}-{i}", "status_code": 201, "body": {"status": "PAID"}}
            if batch == 2 and self.reproduce:
                row.update(status_code=504, body={"error": {"code": "PAYMENT_TIMEOUT"}})
            rows.append(row)
        path = self.root / f"{batch}.json"
        path.write_bytes(prepare.json_bytes({"requests": rows}))
        return {"report": str(path)}

    def result(self):
        path, = self.root.glob("*/*/operator.json")
        return json.loads(path.read_bytes()), path.with_name("incident.json")

    def test_matrix(self):
        answers = json.loads(prepare.CASES.with_name("expected.json").read_bytes())
        self.assertEqual(set(self.cases), set(answers["cases"]))
        self.assertTrue(set(answers["cases"].values()) <= set(answers["rubrics"]))
        with self.assertRaises(ValueError):
            prepare.Case.model_validate({**self.case.model_dump(), "action": "reset"})
        with self.assertRaises(ValueError):
            prepare.prepare(self.cases["c08"])
        self.load.assert_not_called()

    def test_ready(self):
        self.assertEqual(prepare.prepare(self.case), 0)
        audit, path = self.result()
        self.assertEqual(audit["matched_count"], 6)
        self.assertEqual(audit["cleanup"], "ok")
        incident = json.loads(path.read_bytes())
        self.assertEqual(set(incident), {"service_name", "start", "end", "symptom"})
        self.assertEqual(incident["symptom"], "请检查这个时间窗内的订单交易情况。")
        self.lab.assert_called_with("recover")

    def test_normal_does_not_write_faults(self):
        self.reproduce = False
        self.assertEqual(prepare.prepare(self.cases["c07"]), 0)
        self.lab.assert_not_called()

    def test_no_reproduction(self):
        self.reproduce = False
        self.assertEqual(prepare.prepare(self.case), 1)
        audit, path = self.result()
        self.assertEqual(audit["status"], "not_reproduced")
        self.assertFalse(path.exists())

    def test_missing_logs(self):
        self.logs.return_value = []
        self.assertEqual(prepare.prepare(self.case), 1)
        audit, path = self.result()
        self.assertEqual(audit["status"], "telemetry_missing")
        self.assertFalse(path.exists())

    def test_existing_fault(self):
        self.target.read_faults.return_value = prepare.FaultSettings(delay_seconds=4)
        with self.assertRaises(RuntimeError):
            prepare.prepare(self.case)
        self.lab.assert_not_called()
        self.load.assert_not_called()

    def test_both_errors_retained(self):
        self.lab.side_effect = [RuntimeError(), OSError()]
        with self.assertRaises(OSError):
            prepare.prepare(self.case)
        audit, path = self.result()
        self.assertEqual(audit["status"], "cleanup_failed")
        self.assertEqual(audit["experiment_error"], "RuntimeError")
        self.assertEqual(audit["cleanup_error"], "OSError")
        self.assertFalse(path.exists())
        self.assertEqual(self.load.call_count, 1)
