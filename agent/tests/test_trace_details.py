import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.investigation.graph import project_result
from agent.investigation.projection import fits_model_budget, model_evidence, project_span, trace_details
from agent.storage import EvidenceStore
from agent.tests.fixtures import START, END, trace_payload


class TraceDetailsTests(unittest.TestCase):
    def test_error_fields_not_raw_exception_or_attributes(self):
        row = {
            "status": {"code": 2, "message": "ConnectError: No address associated with hostname token=SECRET"},
            "attributes": [
                {"key": "db.statement", "value": {"stringValue": "SECRET"}},
                {"key": "http.status_code", "value": {"intValue": "503"}},
            ],
        }
        span = project_span(row)
        self.assertEqual(span["http_status_code"], 503)
        self.assertEqual(span["status_code"], "STATUS_CODE_ERROR")
        self.assertEqual(span["error_type"], "ConnectError")
        self.assertEqual(span["error_summary"], "主机名无法解析")
        self.assertNotIn("SECRET", json.dumps(span))
        self.assertEqual(project_span({"status": {"message": "SECRET: password=SECRET"}}), {})
        self.assertEqual(project_span({"status": {}}), {})

    def test_local_projection_keeps_late_error(self):
        raw = trace_payload()
        rows = raw["resourceSpans"][0]["scopeSpans"][0]["spans"]
        rows.extend({"name": str(i)} for i in range(20))
        rows.append({"name": "db.pool_hold", "status": {
            "code": "STATUS_CODE_ERROR",
            "message": "TimeoutError: QueuePool limit of size 1 overflow 0 reached, "
                       "connection timed out, timeout 0.25 (see https://SECRET)",
        }})
        obs, observed = project_result("get_trace", raw)
        self.assertTrue(observed and obs["possibly_truncated"])
        self.assertEqual((obs["span_count"], len(obs["spans"])), (22, 20))
        self.assertIn("0.25 秒", obs["spans"][-1]["error_summary"])
        self.assertNotIn("SECRET", json.dumps(obs))

    def test_late_error_survives_byte_budget(self):
        spans = [{"name": str(i) + "x" * 950} for i in range(19)]
        spans.append({"name": "POST", "status_code": "STATUS_CODE_ERROR"})
        with TemporaryDirectory() as folder:
            record = EvidenceStore(Path(folder)).save(
                source="tempo", kind="trace", service="order", start=START, end=END,
                query={}, payload={}, summary="trace", observations=trace_details(spans),
                quality="observed",
            )
        visible = model_evidence(record)
        self.assertTrue(fits_model_budget(visible) and visible["truncated"])
        self.assertEqual(visible["observations"]["spans"][-1], spans[-1])
