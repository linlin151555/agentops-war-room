"""阶段 D 纯离线回归。只读临时合成样本，不触发调查与模型。"""

import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.storage import EvidenceStore, json_bytes
from agent.tests.fixtures import incident

READY = all(find_spec("evaluation." + m) for m in ("score", "metrics", "rag_score"))
if READY:
    from evaluation import metrics, rag_score, score


@unittest.skipUnless(READY, "等待完成阶段 D 评分模块")
class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(score, "ROOT", self.root / "archives"))
        self.folder = self.root / "batch" / "c01"
        self.comp = self.folder / "comparison"
        self.comp.mkdir(parents=True)
        event = incident()
        self.data = event.model_dump(mode="json")
        case = score.read(score.HERE / "cases.json")[0]
        score.save(self.folder / "incident.json", self.data)
        score.save(self.folder / "operator.json", dict(
            status="ready", case=case, batch="batch", cleanup="ok", recovery_ok=True,
            matched_count=1, telemetry_ids=["r"], payment_timeout_seconds=3,
            window={"start": event.start.isoformat(), "end": event.end.isoformat()}))
        self.plan = dict(methods=score.METHODS, repeats=1, model={"name":"fake"},
                         incident_sha256=score.digest(self.data), limits={m:{} for m in score.METHODS})
        score.save(self.comp / "plan.json", self.plan)
        self.out = self.root / "review"

    def make_run(self):
        store = EvidenceStore(score.ROOT)
        e = incident()
        rec = store.save(source="loki", kind="logs", service="order", start=e.start, end=e.end,
                         query={}, payload={"x":1}, summary="模拟", observations={}, quality="observed")
        event = dict(investigation_id=store.investigation_id, workflow="single")
        events = [dict(event, event="tool_result", status="observed", tool_name="query_logs",
                       evidence_id=rec.evidence_id), dict(event, event="investigation_finished")]
        (store.folder / "events.jsonl").write_text("".join(json.dumps(r)+"\n" for r in events))
        row = dict(event, trial=1, incident_sha256=self.plan["incident_sha256"], status="completed",
                   conclusion="likely_cause", limits={}, tool_attempts=1, model_calls=2)
        score.save(self.comp / "01-single.json", row)
        score.save(store.folder / "report.json", dict(
            investigation_id=store.investigation_id, incident=self.data, conclusion="likely_cause",
            report_status="validated", summary="模拟结论", findings=[], missing_evidence=[], tool_errors=[],
            hypotheses=[{"explanation":"模拟依据","evidence_ids":[rec.evidence_id]}]))
        return store.folder / rec.raw_ref

    def test_blind_and_missing(self):
        self.make_run()
        score.export([self.folder], self.out)
        self.assertNotIn("workflow", (self.out / "blind.json").read_text(encoding="utf-8"))
        labels = score.read(self.out / "labels.json")
        label, = labels.values()
        label.update(diagnosis="payment-delay", reason="模拟", support=[True], covered=True,
                     summary_supported=True)
        (self.out / "labels.json").write_bytes(json_bytes(labels))
        score.grade(self.out)
        result = score.read(next(self.out.glob("scores-*.json")))
        self.assertEqual(result["summary"]["dev/single"]["success"]["rate"], 1)
        self.assertIsNone(result["summary"]["dev/rule"]["success"])
        self.assertEqual(result["paired"]["dev/rule-single"]["pending"], 1)

    def test_selected_rows_only(self):
        self.make_run()
        self.plan.update(selected=["01-single", "01-rule"])
        (self.comp / "plan.json").write_bytes(json_bytes(self.plan))
        rows, _ = score.collect([self.folder])
        self.assertEqual([row["method"] for row in rows], ["rule", "single"])
        for row in rows:
            row["passed"] = None
        self.assertEqual(list(metrics.paired(rows)), ["dev/rule-single"])

    def test_changed_raw_file(self):
        raw = self.make_run()
        score.export([self.folder], self.out)
        raw.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            score.grade(self.out)

    def test_denominators(self):
        rows, _ = score.collect([self.folder])
        for i, r in enumerate(rows):
            r.update(method="single", status="completed" if i != 1 else "timed_out",
                     trial=i+1, passed=i != 1, support=[], covered=None)
        summary = metrics.summarize(rows)
        self.assertEqual(summary["success"], metrics.ratio(2, 3))
        self.assertEqual(summary["pass_at_3"]["rate"], 1)
        self.assertEqual(summary["pass_all_3"]["rate"], 0)
        self.assertIsNone(summary["citation_integrity"]["rate"])
        self.assertIsNone(summary["tokens_per_success"])

    def test_unreviewed_and_unsupported(self):
        self.make_run()
        rows, _ = score.collect([self.folder])
        row = next(r for r in rows if r["method"] == "single")
        label = dict(diagnosis="payment-delay", reason="模拟", support=[None], covered=True,
                     summary_supported=True, gap_explained=None)
        score.verdict(row, label)
        self.assertIsNone(row["passed"])
        label["support"] = [False]
        score.verdict(row, label)
        self.assertFalse(row["passed"])

    def test_failure_separate(self):
        r = dict(kind="failure", status="failed", faults=["query_logs"], packet={},
                 stop_reason="tools_unavailable", conclusion="insufficient_evidence")
        score.verdict(r, {})
        self.assertTrue(r["handled"])
        self.assertFalse(r["passed"])
        r["faults"] = []
        score.verdict(r, {})
        self.assertIsNone(r["handled"])

    def test_replay_pairs(self):
        base = dict(case="cf01", group="replay/cf01", method="single", passed=True,
                    data_hash="fixed", review={"diagnosis": "payment-delay"})
        rewrite = dict(base, case="p1", group="replay/p1", passed=False)
        pair, = metrics.contrasts([base, rewrite])
        self.assertTrue(pair["same_label"])
        self.assertEqual(pair["passed"], [True, False])
        rewrite["data_hash"] = "different"
        with self.assertRaises(ValueError):
            metrics.contrasts([base, rewrite])

    def test_rag(self):
        hits = [dict(chunk=dict(chunk_id=k, doc_id=k, section="s", text=k)) for k in ("a","b")]
        case = dict(kind="direct", query="q", expected_doc="b", expected_section="s",
                    hits=hits, status="answered", answers=[dict(text="x", chunk_ids=["b"])])
        report = dict(mode="ask", cases=[case, dict(kind="outside", query="u", status="fallback",
                                                   hits=[], answers=[])])
        review = rag_score.annotations(report)
        result = rag_score.summarize(report, review)
        self.assertEqual(result["section_mrr_3"], 0.5)
        self.assertEqual(result["refusal"]["rate"], 0)
        self.assertIsNone(result["correctness"])
        review["labels"][0]["correct"] = False
        review["labels"][0]["answers"][0]["supported_by_source"] = True
        result = rag_score.summarize(report, review)
        self.assertEqual(result["correctness"]["rate"], 0)
        self.assertEqual(result["support"]["rate"], 1)
