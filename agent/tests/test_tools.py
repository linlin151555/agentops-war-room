import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from agent.investigation.graph import model_evidence, run_tool
from agent.investigation.projection import MAX_MODEL_EVIDENCE_BYTES, model_json
from agent.storage import EvidenceStore
from agent.tests.fixtures import END, START, TRACE_ID, incident, log_payload, metric_payload
from app.observability.queries import EvidenceClient, MAX_EVIDENCE_RESPONSE_BYTES, ResponseTooLargeError


class DirectToolTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = EvidenceStore(Path(directory))
        self.incident = incident()

    def install_backend(self, handler):
        self.enterContext(patch(
            "agent.tools._create_client",
            side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(handler)),
        ))

    def test_metrics_use_incident_window_and_archive_original(self):
        requests = []
        payload = metric_payload("1", "NaN", "3")

        def backend(request):
            requests.append(request)
            return httpx.Response(200, json=payload)

        self.install_backend(backend)
        call = {
            "name": "query_metrics",
            "args": {"service_name": "payment", "start": "ignored", "end": "ignored", "metric": "up"},
        }
        record = run_tool(call, self.incident, {}, self.store)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual((request.method, request.url.path), ("GET", "/api/v1/query_range"))
        self.assertIn('service_name="payment"', request.url.params["query"])
        self.assertEqual(float(request.url.params["start"]), START.timestamp())
        self.assertEqual(float(request.url.params["end"]), END.timestamp())
        self.assertEqual(record.observations, {"sample_count": 2, "minimum": 1.0, "maximum": 3.0})
        self.assertEqual(record.query, {"service_name": "payment", "metric": "up"})
        raw = (self.store.folder / record.raw_ref).read_bytes()
        self.assertEqual(json.loads(raw), payload)
        self.assertEqual(sha256(raw).hexdigest(), record.raw_sha256)

    def test_empty_metrics_are_archived_as_empty(self):
        self.install_backend(lambda _: httpx.Response(200, json=metric_payload()))
        record = run_tool({"name": "query_metrics", "args": {}}, self.incident, {}, self.store)
        self.assertEqual(record.quality, "empty")
        self.assertIn(record.evidence_id, json.loads(self.store.index_path.read_bytes()))

    def test_http_and_json_errors_do_not_create_evidence(self):
        for response, expected in (
            (httpx.Response(503), httpx.HTTPStatusError),
            (httpx.Response(200, text="not JSON"), ValueError),
        ):
            with self.subTest(expected=expected), patch(
                "agent.tools._create_client",
                side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(lambda _: response)),
            ), self.assertRaises(expected):
                run_tool({"name": "query_metrics", "args": {}}, self.incident, {}, self.store)
        self.assertEqual(json.loads(self.store.index_path.read_bytes()), {})
        self.assertFalse(list((self.store.folder / "raw").iterdir()))

    def test_rejected_arguments_never_reach_http(self):
        self.install_backend(lambda request: self.fail(f"unexpected HTTP request: {request.url}"))
        rejected = (
            ("query_metrics", {"metric": "unknown"}),
            ("query_logs", {"request_id": "bad id"}),
            ("query_logs", {"limit": True}),
            ("query_logs", {"limit": 200}),
            ("query_logs", {"event": "faults_changed"}),
            ("get_trace", {"trace_id": TRACE_ID}),
        )
        for name, args in rejected:
            with self.subTest(name=name, args=args), self.assertRaises(ValueError):
                run_tool({"name": name, "args": args}, self.incident, {}, self.store)

    def test_log_projection_keeps_only_bounded_business_fields(self):
        rows = [
            {"event": "faults_changed", "delay_seconds": 5},
            {"event": "request_completed", "path": "/lab/faults"},
            *({"event": "request_completed", "trace_id": TRACE_ID, "message": "lab marker"}
              for _ in range(14)),
        ]
        self.install_backend(lambda _: httpx.Response(200, json=log_payload(*rows)))
        discovered = {}
        record = run_tool({"name": "query_logs", "args": {}}, self.incident, discovered, self.store)
        observations = model_evidence(record)["observations"]
        self.assertEqual(observations["matched_rows"], 14)
        self.assertEqual(observations["logs"], [{"event": "request_completed", "trace_id": TRACE_ID}] * 12)
        self.assertEqual(discovered, {TRACE_ID: "order"})
        self.assertIn("faults_changed", (self.store.folder / record.raw_ref).read_text(encoding="utf-8"))

    def test_large_response_stops_streaming_without_archiving(self):
        chunk = b"x" * (64 * 1024)

        class LargeResponse(httpx.SyncByteStream):
            def __init__(self):
                self.bytes_read = 0
                self.closed = False

            def __iter__(self):
                for _ in range(64):
                    self.bytes_read += len(chunk)
                    yield chunk

            def close(self):
                self.closed = True

        body = LargeResponse()
        self.install_backend(lambda _: httpx.Response(200, stream=body))
        with self.assertRaises(ResponseTooLargeError):
            run_tool({"name": "query_metrics", "args": {}}, self.incident, {}, self.store)
        self.assertEqual(body.bytes_read, MAX_EVIDENCE_RESPONSE_BYTES + len(chunk))
        self.assertTrue(body.closed)
        self.assertEqual(json.loads(self.store.index_path.read_bytes()), {})
        self.assertFalse(list((self.store.folder / "raw").iterdir()))

    def test_model_projection_limits_utf8_bytes_without_cutting_records(self):
        large_value = "汉" * MAX_MODEL_EVIDENCE_BYTES
        payload = log_payload(
            {"event": "request_completed", "request_id": large_value},
            {"event": "request_completed", "request_id": "request-2"},
        )
        self.install_backend(lambda _: httpx.Response(200, json=payload))
        record = run_tool({"name": "query_logs", "args": {}}, self.incident, {}, self.store)
        visible = model_evidence(record)
        self.assertTrue(record.truncated)
        self.assertLessEqual(len(model_json(visible).encode("utf-8")), MAX_MODEL_EVIDENCE_BYTES)
        self.assertEqual(visible["observations"]["matched_rows"], 2)
        self.assertEqual(visible["observations"]["logs"],
                         [{"event": "request_completed", "request_id": "request-2"}])
        self.assertEqual(json.loads((self.store.folder / record.raw_ref).read_bytes()), payload)


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = EvidenceStore(Path(directory))

    def save(self, value):
        return self.store.save(
            source="prometheus", kind="metrics", service="order", start=START, end=END,
            query={"metric": "up"}, payload=metric_payload(value),
            summary="指标采样", observations={}, quality="observed",
        )

    def test_duplicate_is_reused_and_changed_payload_gets_its_own_id(self):
        first = self.save("1")
        self.assertEqual(self.save("1"), first)
        changed = self.save("0")
        self.assertNotEqual(first.evidence_id, changed.evidence_id)
        self.assertEqual(set(json.loads(self.store.index_path.read_bytes())),
                         {first.evidence_id, changed.evidence_id})
        self.assertEqual(len(list((self.store.folder / "raw").iterdir())), 2)

    def test_raw_write_failure_leaves_index_empty_and_allows_retry(self):
        with patch("agent.storage.write_atomic", side_effect=OSError("disk error")):
            with self.assertRaisesRegex(OSError, "disk error"):
                self.save("1")
        self.assertEqual(json.loads(self.store.index_path.read_bytes()), {})
        record = self.save("1")
        self.assertIn(record.evidence_id, json.loads(self.store.index_path.read_bytes()))
