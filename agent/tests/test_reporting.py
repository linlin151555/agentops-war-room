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

    def report(self, proposal, **options):
        return save_report(self.store, {
            "incident": incident(),
            "evidence": {self.record.evidence_id: self.record},
            "report_draft": proposal,
            **options,
            "model_rounds": 1,
            "tool_attempts": 1,
            "tool_errors": [],
        })

    def test_short_ids_restore_findings_and_hypotheses_before_validation(self):
        proposal = draft("E1")
        proposal["conclusion"] = "likely_cause"
        proposal["hypotheses"] = [
            {"explanation": "待复核", "confidence": "low", "evidence_ids": ["E1"]},
        ]
        key = self.record.evidence_id
        report = self.report(json.dumps(proposal), evidence_map={"E1": key})
        self.assertEqual(report["report_status"], "validated")
        for section in ("findings", "hypotheses"):
            self.assertEqual(report[section][0]["evidence_ids"], [key])
        self.assertEqual(report["evidence_links"], {key: self.record.raw_ref})

    def test_invalid_alias_preserves_original_draft_and_position(self):
        mapping = {"E1": self.record.evidence_id}
        for wrong in ("E2", "E01", "R1", self.record.evidence_id):
            with self.subTest(wrong=wrong):
                proposal = draft("E1")
                proposal["findings"][0]["evidence_ids"].append(wrong)
                text = json.dumps(proposal)
                report = self.report(text, evidence_map=mapping)
                self.assertEqual(report["report_status"], "fallback")
                self.assertEqual(report["validation_issue"], {
                    "code": "foreign_evidence", "path": "findings[0].evidence_ids[1]",
                    "evidence_ids": [wrong],
                })
                rejected = json.loads((self.store.folder / "rejected_draft.json").read_bytes())
                self.assertEqual(rejected["draft_text"], text)
                self.assertEqual(rejected["evidence_map"], mapping)

    def test_short_id_cannot_bypass_ownership_or_raw_verification(self):
        text = json.dumps(draft("E1"))
        report = self.report(text, evidence_map={"E1": "ev_" + "0" * 24})
        self.assertEqual(report["validation_issue"]["code"], "foreign_evidence")
        (self.store.folder / self.record.raw_ref).write_bytes(b"{}")
        report = self.report(text, evidence_map={"E1": self.record.evidence_id})
        self.assertEqual(report["validation_issue"]["code"], "invalid_evidence")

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

    def test_foreign_id_locates_second_reference_and_preserves_original(self):
        bad = "ev_caad19467f91dea9ef7a9c38"
        proposal = draft(self.record.evidence_id, self.record.evidence_id)
        proposal["findings"][1]["evidence_ids"].append(bad)
        text = json.dumps(proposal, ensure_ascii=False)
        report = self.report(text)
        self.assertEqual(report["report_status"], "fallback")
        self.assertEqual(report["evidence_links"], {})
        self.assertEqual(report["validation_issue"], {
            "code": "foreign_evidence", "path": "findings[1].evidence_ids[1]", "evidence_ids": [bad]})
        saved = json.loads((self.store.folder / report["rejected_draft_ref"]).read_bytes())
        self.assertEqual(saved["draft_text"], text)
        self.assertNotIn(bad, saved["available_evidence"])
        self.assertIn("findings[1].evidence_ids[1]", (self.store.folder / "report.md").read_text("utf8"))

    def test_empty_only_hypothesis_and_mixed_control(self):
        empty = self.save_record(self.store, quality="empty")
        proposal = draft(self.record.evidence_id)
        proposal["conclusion"] = "likely_cause"
        proposal["hypotheses"] = [
            dict(explanation="有采样", evidence_ids=[self.record.evidence_id], confidence="medium"),
            dict(explanation="仅空查询", evidence_ids=[empty.evidence_id], confidence="low"),
        ]
        state = dict(incident=incident(), evidence={r.evidence_id: r for r in (self.record, empty)},
                     tool_errors=[], model_rounds=1, tool_attempts=2, report_draft=json.dumps(proposal))
        report = save_report(self.store, state)
        self.assertEqual(report["validation_issue"], {
            "code": "empty_observations", "path": "hypotheses[1].evidence_ids",
            "evidence_ids": [empty.evidence_id]})
        self.assertEqual(report["report_status"], "fallback")
        proposal["hypotheses"][1]["evidence_ids"].append(self.record.evidence_id)
        proposal["hypotheses"][1]["explanation"] = "两次查询分别为空和有采样"
        state["report_draft"] = json.dumps(proposal)
        self.assertEqual(save_report(self.store, state)["report_status"], "validated")

    def test_bad_structure_and_model_failure_are_distinct(self):
        proposal = draft(self.record.evidence_id)
        del proposal["findings"][0]["statement"]
        report = self.report(json.dumps(proposal))
        self.assertEqual(report["validation_issue"]["path"], "findings[0].statement")
        other = EvidenceStore(self.directory)
        report = save_report(other, dict(incident=incident(), evidence={}, tool_errors=[],
                             model_rounds=0, tool_attempts=0, report_error="report_model_failed"))
        self.assertNotIn("validation_issue", report)
        self.assertFalse((other.folder / "rejected_draft.json").exists())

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
