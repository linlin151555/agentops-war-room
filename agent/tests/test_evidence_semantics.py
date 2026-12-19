import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.investigation.graph import project_result
from agent.investigation.projection import model_evidence
from agent.investigation.request_facts import request_facts
from agent.storage import EvidenceStore
from agent.tests.fixtures import START, END, log_payload, metric_payload


class EvidenceSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))

    def payment(self, *rows):
        return self.store.save(
            source="loki", kind="logs", service="payment", start=START, end=END,
            query={"service_name": "payment"}, payload=log_payload(*rows),
            summary="支付日志", quality="observed", observations={"logs": list(rows)})

    def metric(self, name, *values):
        payload = metric_payload(*values)
        obs, observed = project_result("query_metrics", payload)
        record = self.store.save(
            source="prometheus", kind="metrics", service="order", start=START, end=END,
            query={"metric": name}, payload=payload, summary="监控",
            quality="observed" if observed else "empty", observations=obs)
        return model_evidence(record)

    def test_http_200_requires_own_terminal_event(self):
        http = self.payment(dict(request_id="r1", event="request_completed", status_code=200))
        other = self.payment(dict(request_id="r2", event="payment_completed", payment_status="SUCCEEDED"))
        self.assertEqual(request_facts([http, other])["R1"]["payment_terminal_status"], "unknown")
        records = [http]
        for status in ("SUCCEEDED", "FAILED"):
            event = self.payment(dict(request_id="r1", event="payment_completed", payment_status=status))
            self.assertEqual(request_facts([http, event])["R1"]["payment_terminal_status"], status)
            records.append(event)
        self.assertEqual(request_facts(records)["R1"]["payment_terminal_status"], "unknown")

    def test_rate_is_not_a_ratio(self):
        visible = self.metric("errors", "0", "0.1413")
        self.assertEqual(visible["observations"]["maximum"], 0.1413)
        self.assertEqual(visible["metric_context"]["unit"], "错误请求数/秒")
        self.assertEqual(visible["metric_context"]["lookback_seconds"], 30)
        self.assertIn("占比未知", visible["metric_context"]["interpretation"])

    def test_empty_and_scrape_failure_are_distinct(self):
        for values, expected in [
            ((), "没有有效样本"), (("0",), "均为抓取失败"),
            (("0", "1"), "抓取失败和成功"), (("1",), "均为抓取成功"),
        ]:
            with self.subTest(values=values):
                self.assertIn(expected, self.metric("up", *values)["metric_context"]["interpretation"])
