import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.investigation.reporting import effective_records, parse_draft, validate_references
from agent.storage import EvidenceStore
from agent.tests.fixtures import START, END, draft, log_payload, metric_payload
from evaluation.baseline import decide


class NormalOrderTests(unittest.TestCase):
    def setUp(self):
        self.store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))

    def records(self, *, tail=200, upstream=False, payment_id="r1", minimum=1):
        def logs(service, event, rows):
            return self.store.save(
                source="loki", kind="logs", service=service, start=START, end=END,
                query={"service_name": service, "event": event, "limit": 50},
                payload=log_payload(*rows), summary="日志", quality="observed",
                observations={"logs": rows[:12], "matched_rows": len(rows),
                              "possibly_truncated": len(rows) > 12,
                              "display_truncated": len(rows) > 12,
                              "upstream_may_be_truncated": upstream})

        http = [{"request_id": "r1", "event": "request_completed", "status_code": 201}]
        http.extend({"event": "request_completed", "status_code": 200} for _ in range(11))
        http.append({"event": "request_completed", "status_code": tail})
        return {
            "http": logs("order", "request_completed", http),
            "order": logs("order", "order_completed", [
                {"request_id": "r1", "event": "order_completed", "order_status": "PAID"}]),
            "payment": logs("payment", "payment_completed", [
                {"request_id": payment_id, "event": "payment_completed", "payment_status": "SUCCEEDED"}]),
            "up": self.store.save(source="prometheus", kind="metrics", service="payment",
                start=START, end=END, query={"metric": "up"}, payload=metric_payload(str(minimum)),
                summary="抓取状态", quality="observed",
                observations={"sample_count": 1, "minimum": minimum, "maximum": minimum}),
        }

    def validate(self, records, errors=(), omit=None):
        evidence = {r.evidence_id: r for r in records.values()}
        proposal = draft(*(r.evidence_id for k, r in records.items() if k != omit))
        proposal["conclusion"] = "no_anomaly_observed"
        return validate_references(parse_draft(json.dumps(proposal)), self.store, evidence, list(errors))

    def test_display_only_truncation_and_unrelated_errors(self):
        records = self.records()
        self.assertEqual(len(self.validate(records, ["search_traces: tool_budget_exhausted"])), 4)
        self.assertEqual(decide(records, [], store=self.store).conclusion, "no_anomaly_observed")

    def test_missing_or_conflicting_evidence_blocks_both(self):
        for change in ({"tail": 503}, {"upstream": True}, {"payment_id": "r2"}, {"minimum": 0}, {}):
            with self.subTest(change=change):
                records = self.records(**change)
                if not change:
                    del records["payment"]
                with self.assertRaises(ValueError):
                    self.validate(records)
                self.assertEqual(decide(records, [], store=self.store).conclusion, "insufficient_evidence")

    def test_required_reference_cannot_be_omitted(self):
        with self.assertRaises(ValueError):
            self.validate(self.records(), omit="payment")

    def test_up_alone_is_not_a_transaction(self):
        with self.assertRaises(ValueError):
            self.validate({"up": self.records()["up"]})

    def test_uncited_error_still_blocks_normal(self):
        records = self.records()
        records["failure"] = self.store.save(
            source="loki", kind="logs", service="order", start=START, end=END,
            query={"event": "payment_timeout"}, payload=log_payload({"event": "payment_timeout"}),
            summary="支付超时", quality="observed",
            observations={"event_counts": {"payment_timeout": 1}})
        with self.assertRaisesRegex(ValueError, "异常事件"):
            self.validate(records, omit="failure")

    def test_cannot_use_tampered_hidden_rows(self):
        records = self.records()
        (self.store.folder / records["http"].raw_ref).write_bytes(b"{}")
        self.assertEqual(decide(records, [], store=self.store).conclusion, "insufficient_evidence")

    def test_larger_query_must_cover_original_and_expose_late_failures(self):
        def http_log(rows, limit, **filters):
            return self.store.save(
                source="loki", kind="logs", service="order", start=START, end=END,
                query={"service_name": "order", "limit": limit, **filters},
                payload=log_payload(*rows), summary="日志", quality="observed",
                observations={"logs": rows[:12], "matched_rows": len(rows), "returned_rows": len(rows),
                              "display_truncated": len(rows) > 12,
                              "upstream_may_be_truncated": len(rows) >= limit})

        ok = {"event": "request_completed", "status_code": 200}
        original = [{"request_id": "r1", "event": "request_completed", "status_code": 201}] + [ok] * 49
        old = http_log(original, 50)
        records = self.records()
        records["http"] = old
        records["expanded"] = http_log(original + [ok], 100)
        self.assertEqual(len(self.validate(records, omit="http")), 4)
        for other in (http_log(original + [ok] * 50, 100),
                      http_log(original[:-1], 100),
                      http_log(original, 100, event="request_completed")):
            self.assertEqual(effective_records([old, other], self.store), [old, other])
        records["expanded"] = http_log(original + [dict(ok, status_code=503)], 100)
        with self.assertRaisesRegex(ValueError, "业务日志存在异常"):
            self.validate(records, omit="http")
