import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent.investigation.reporting import resolve_requests, save_report, ReportDraft
from agent.investigation.request_facts import check_ids, request_facts, unlinked_timeout
from agent.storage import EvidenceStore
from agent.tests.fixtures import draft, log_payload
from evaluation.replay import snapshot


class RequestFactTests(unittest.TestCase):
    def setUp(self):
        self.store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))

    def load(self, case):
        self.incident, data = snapshot(case)
        records = []
        for service, entries in data["logs"].items():
            rows = [row for _, row in entries]
            records.append(self.store.save(
                source="loki", kind="logs", service=service, start=self.incident.start,
                end=self.incident.end, query={"service_name": service}, payload=log_payload(*rows),
                summary="请求日志", observations={"logs": rows}, quality="observed" if rows else "empty"))
        return records

    def submit(self, records, proposal):
        return save_report(self.store, dict(
            incident=self.incident, evidence={r.evidence_id: r for r in records},
            tool_errors=[], report_draft=json.dumps(proposal), model_rounds=1, tool_attempts=2))

    def test_timeout_signal_alone_cannot_explain_cause(self):
        for case in ("cf02", "c08"):
            with self.subTest(case=case):
                records = self.load(case)
                ids = [records[0].evidence_id]
                proposal = draft(*ids)
                proposal.update(conclusion="likely_cause", hypotheses=[
                    dict(explanation="等待支付超时导致 504", confidence="high", evidence_ids=ids)])
                report = self.submit(records, proposal)
                self.assertEqual(report["report_status"], "validated")
                self.assertEqual(report["original_conclusion"], "likely_cause")
                self.assertEqual(report["conclusion"], "insufficient_evidence")
                self.assertEqual(report["hypotheses"], [])
                statement = report["findings"][0]["statement"]
                self.assertIn("504", statement)
                self.assertEqual("等待支付超时" in statement, case == "cf02")
                self.assertEqual("PAYMENT_UNKNOWN" in statement, case == "cf02")
                self.assertIn("r1", report["missing_evidence"][0])
                original = json.loads((self.store.folder / report["original_draft_ref"]).read_bytes())
                self.assertEqual(json.loads(original["draft_text"]), proposal)

    def test_supported_delay_and_model_abstention_are_not_overwritten(self):
        for case in ("cf00", "cf02"):
            with self.subTest(case=case):
                records = self.load(case)
                ids = [r.evidence_id for r in records]
                proposal = draft(*ids)
                if case == "cf00":
                    proposal.update(conclusion="likely_cause", hypotheses=[
                        dict(explanation="同请求 Payment 响应晚于等待超时", confidence="high", evidence_ids=ids)])
                report = self.submit(records, proposal)
                self.assertEqual(report["report_status"], "validated")
                self.assertEqual(report["conclusion"], proposal["conclusion"])
                self.assertNotIn("request_correction", report)

    def test_empty_hypothesis_is_still_rejected_before_timeout_correction(self):
        records = self.load("cf02")
        proposal = draft(records[0].evidence_id)
        proposal.update(conclusion="likely_cause", hypotheses=[
            dict(explanation="下游超时", confidence="high", evidence_ids=[records[1].evidence_id])])
        report = self.submit(records, proposal)
        self.assertEqual(report["report_status"], "fallback")
        self.assertEqual(report["validation_issue"]["code"], "empty_observations")
        self.assertNotIn("request_correction", report)

    def test_another_timeout_does_not_erase_pool_wait_evidence(self):
        self.incident, _ = snapshot("cf02")
        records = []
        for service, rows in (
            ("order", [{"event": "payment_timeout", "request_id": "r1"},
                       {"event": "request_completed", "request_id": "r1", "status_code": 504},
                       {"event": "payment_db_pool_timeout", "request_id": "r2"},
                       {"event": "request_completed", "request_id": "r2", "status_code": 503}]),
            ("payment", [{"event": "db_pool_wait_timeout", "request_id": "r2"}]),
        ):
            records.append(self.store.save(
                source="loki", kind="logs", service=service, start=self.incident.start,
                end=self.incident.end, query={"service_name": service}, payload=log_payload(*rows),
                summary="业务日志", observations={"logs": rows}, quality="observed"))
        ids = [r.evidence_id for r in records]
        proposal = draft(*ids)
        proposal.update(conclusion="likely_cause", hypotheses=[
            dict(explanation="r2 两侧记录连接池等待超时", confidence="high", evidence_ids=ids)])
        report = self.submit(records, proposal)
        self.assertEqual(report["conclusion"], "likely_cause")
        self.assertNotIn("request_correction", report)

    def test_same_request_with_and_without_trace(self):
        for case in ("cf01", "cf00"):
            with self.subTest(case=case):
                records = self.load(case)
                facts = request_facts(records)
                self.assertEqual(list(facts), ["R1"])
                fact = facts["R1"]
                self.assertEqual(fact["payment_timing"], "matched")
                self.assertEqual(fact["payment_end_minus_timeout_ms"], 1020)
                self.assertEqual(fact["timeline"][-1]["duration_ms"], 4020)
                self.assertEqual(fact["evidence_ids"], [r.evidence_id for r in records])
                proposal = draft(records[0].evidence_id)
                proposal["findings"][0]["statement"] = "[R1] 下游晚于上游超时结束"
                result = resolve_requests(ReportDraft.model_validate(proposal), facts)
                self.assertIn("request_id=r1", result.findings[0].statement)
                self.assertEqual(result.findings[0].evidence_ids, fact["evidence_ids"])

    def test_separate_requests_keep_504_without_false_diagnosis(self):
        records = self.load("cf03")
        facts = request_facts(records)
        self.assertEqual(facts["R1"]["payment_timing"], "missing")
        self.assertNotIn("payment_end_minus_timeout_ms", facts["R1"])
        ids = [r.evidence_id for r in records]
        proposal = draft(*ids)
        proposal.update(conclusion="likely_cause", hypotheses=[
            dict(explanation="Payment 响应慢导致超时", confidence="high", evidence_ids=ids)])
        report = save_report(self.store, dict(incident=self.incident, evidence=dict(zip(ids, records)),
            tool_errors=[], report_draft=json.dumps(proposal), model_rounds=1, tool_attempts=2))
        self.assertEqual(report["conclusion"], "insufficient_evidence")
        self.assertIn("request_correction", report)
        self.assertIn("504", report["findings"][0]["statement"])
        self.assertIn("r1", report["missing_evidence"][0])
        self.assertEqual(list(report["evidence_links"]), ids[:1])

    def test_conflicting_ids_cannot_bridge_services(self):
        for key, value in (("request_id", "r2"), ("trace_id", "2" * 32)):
            records = self.load("cf01")
            records[1].observations["logs"][0][key] = value
            facts = request_facts(records)
            self.assertEqual(len(facts), 2)
            self.assertTrue(all(f["conflict"] for f in facts.values()))
            self.assertNotIn("matched", [f.get("payment_timing") for f in facts.values()])

    def test_wrong_id_is_not_authorized_by_another_record(self):
        order, payment = self.load("cf03")
        with self.assertRaises(ValueError):
            check_ids("请求 r1", [payment])
        with self.assertRaises(ValueError):
            check_ids("Trace " + "2" * 32, [order])
        check_ids("请求 r1", [order])

    def test_one_matched_request_does_not_explain_another_in_the_same_logs(self):
        order, payment = self.load("cf03")
        order.observations["logs"].append({"event": "payment_timeout", "request_id": "r2"})
        facts = request_facts([order, payment])
        ids = [order.evidence_id, payment.evidence_id]
        self.assertTrue(unlinked_timeout(facts, ids, "r1 等待超时"))
        self.assertFalse(unlinked_timeout(facts, ids, "r2 等待超时"))
