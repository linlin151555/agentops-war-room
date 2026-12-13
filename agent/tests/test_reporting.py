import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.investigation.reporting import parse_draft, save_report, validate_references
from agent.storage import EvidenceStore
from agent.tests.fixtures import END, START, draft, incident, metric_payload


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = EvidenceStore(self.directory)
        self.record = self.save_record(self.store)

    def save_record(self, store, quality="observed"):
        payload = metric_payload("1") if quality == "observed" else metric_payload()
        return store.save(
            source="prometheus", kind="metrics", service="order", start=START, end=END,
            query={"metric": "up"}, payload=payload, summary="指标采样",
            observations={}, quality=quality,
        )

    def report(self, proposal):
        return save_report(self.store, {
            "incident": incident(),
            "evidence": {self.record.evidence_id: self.record},
            "report_draft": proposal,
            "model_rounds": 1,
            "tool_attempts": 1,
            "tool_errors": [],
        })

    def test_fenced_json_produces_validated_report_and_markdown(self):
        evidence_id = self.record.evidence_id
        report = self.report("```json\n" + json.dumps(draft(evidence_id)) + "\n```")
        self.assertEqual(report["report_status"], "validated")
        self.assertEqual(report["evidence_links"], {evidence_id: self.record.raw_ref})
        self.assertEqual(json.loads((self.store.folder / "report.json").read_bytes()), report)
        self.assertIn(f"[{evidence_id}]({self.record.raw_ref})",
                      (self.store.folder / "report.md").read_text(encoding="utf-8"))

    def test_invalid_drafts_and_missing_references_fall_back(self):
        for proposal in ("invalid JSON", json.dumps(draft("ev_" + "0" * 24))):
            with self.subTest(proposal=proposal):
                report = self.report(proposal)
                self.assertEqual(report["report_status"], "fallback")
                self.assertEqual(report["conclusion"], "insufficient_evidence")
                self.assertEqual(report["evidence_links"], {})

    def test_tampered_raw_evidence_falls_back(self):
        (self.store.folder / self.record.raw_ref).write_bytes(b"{}")
        report = self.report(json.dumps(draft(self.record.evidence_id)))
        self.assertEqual(report["report_status"], "fallback")
        self.assertIn("原始证据内容校验失败", report["validation_error"])

    def test_same_evidence_id_from_another_investigation_is_rejected(self):
        other = self.save_record(EvidenceStore(self.directory))
        self.assertEqual(other.evidence_id, self.record.evidence_id)
        proposal = parse_draft(json.dumps(draft(other.evidence_id)))
        with self.assertRaisesRegex(ValueError, "引用不属于本次调查"):
            validate_references(proposal, self.store, {other.evidence_id: other}, [])

    def test_empty_observations_cannot_support_a_likely_cause(self):
        empty = self.save_record(self.store, quality="empty")
        proposal = draft(empty.evidence_id)
        proposal["conclusion"] = "likely_cause"
        proposal["hypotheses"] = [{
            "explanation": "从空响应推断的原因", "evidence_ids": [empty.evidence_id],
            "confidence": "low",
        }]
        parsed = parse_draft(json.dumps(proposal))
        with self.assertRaisesRegex(ValueError, "实际观测"):
            validate_references(parsed, self.store, {empty.evidence_id: empty}, [])
