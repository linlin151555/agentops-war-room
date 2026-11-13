"""Metrics cardinality, actual span parenting, SQL events, pool release and query boundaries."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.common import JsonFormatter, configure_http, request_id_context
from app.db.database import Database
from app.observability.queries import EvidenceClient, log_rows, trace_spans, window
from app.observability.telemetry import Telemetry
from app.order import create_app as order_app
from app.payment import create_app as payment_app
from app.tests.support import DatabaseTestCase


def provider(service, exporter):
    result = TracerProvider(resource=Resource.create({"service.name": service}))
    result.add_span_processor(SimpleSpanProcessor(exporter))
    return result


class MetricsTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_templates_exclude_probe_noise_and_count_errors(self):
        app = FastAPI()
        configure_http(app, "test-metrics")

        @app.get("/objects/{object_id}")
        async def get(object_id: str):
            if object_id == "broken":
                raise RuntimeError("test error")
            return {"id": object_id}

        telemetry = Telemetry("test-metrics")
        telemetry.install(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for item in ["one", "two", "broken"]:
                await client.get("/objects/" + item)
            await client.get("/health")
            response = await client.get("/metrics")
        self.assertEqual(telemetry.registry.get_sample_value("http_server_requests_total", {
            "service_name": "test-metrics", "method": "GET", "route": "/objects/{object_id}", "status_code": "200"}), 2)
        self.assertEqual(telemetry.registry.get_sample_value("http_server_errors_total", {
            "service_name": "test-metrics", "method": "GET", "route": "/objects/{object_id}"}), 1)
        self.assertNotIn('route="/objects/one"', response.text)
        self.assertNotIn('route="/health"', response.text)
        self.assertNotIn('route="/metrics"', response.text)
        self.assertIn("http_server_duration_seconds_bucket", response.text)
        self.assertEqual(telemetry.registry.get_sample_value("http_server_in_flight", {"service_name": "test-metrics"}), 0)

    async def test_json_log_contains_current_trace_and_span_ids(self):
        exporter = InMemorySpanExporter()
        traces = provider("test-logs", exporter)
        token = request_id_context.set("log-correlation")
        try:
            with traces.get_tracer("test").start_as_current_span("business") as span:
                record = logging.LogRecord("payment", logging.INFO, "", 1, "payment_started", (), None)
                row = json.loads(JsonFormatter().format(record))
                self.assertEqual(row["trace_id"], f"{span.get_span_context().trace_id:032x}")
                self.assertEqual(row["span_id"], f"{span.get_span_context().span_id:016x}")
                self.assertEqual(row["request_id"], "log-correlation")
        finally:
            request_id_context.reset(token)
            traces.shutdown()


class TraceAndPoolTests(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.exporter = InMemorySpanExporter()
        self.providers = []

    def telemetry(self, service):
        traces = provider(service, self.exporter)
        self.providers.append(traces)
        return Telemetry(service, provider=traces)

    async def asyncTearDown(self):
        for traces in self.providers:
            traces.shutdown()
        await super().asyncTearDown()

    async def test_order_httpx_payment_and_sql_share_trace_and_parenting(self):
        payment = payment_app(database_url=self.url, telemetry=self.telemetry("payment"))
        order = order_app(database_url=self.url, telemetry=self.telemetry("order"),
                          transport=httpx.ASGITransport(app=payment))
        async with payment.router.lifespan_context(payment), order.router.lifespan_context(order):
            self.exporter.clear()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=order), base_url="http://order") as client:
                response = await client.post("/orders", json={"product_id": "book", "quantity": 2},
                                             headers={"X-Request-ID": "trace-parenting"})
            self.assertEqual(response.status_code, 201)
            trace_id = int(response.headers["X-Trace-ID"], 16)
        spans = [span for span in self.exporter.get_finished_spans() if span.context.trace_id == trace_id]
        server_spans = [span for span in spans if span.kind == SpanKind.SERVER]
        self.assertEqual(len(server_spans), 2)
        payment_span = next(span for span in server_spans if span.resource.attributes["service.name"] == "payment")
        client_span = next(span for span in spans if span.kind == SpanKind.CLIENT and "db.system" not in span.attributes)
        self.assertEqual(payment_span.parent.span_id, client_span.context.span_id)
        db_spans = [span for span in spans if span.attributes.get("db.system") == "sqlite"
                    and span.resource.attributes["service.name"] == "payment"]
        self.assertTrue(db_spans)
        self.assertTrue(all(span.parent.span_id == payment_span.context.span_id for span in db_spans))

    async def test_incoming_w3c_traceparent_is_preserved(self):
        app = order_app(database_url=self.url, telemetry=self.telemetry("order"))
        trace_id, parent_id = "1234567890abcdef1234567890abcdef", "1234567890abcdef"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://order") as client:
            response = await client.get("/products", headers={"traceparent": f"00-{trace_id}-{parent_id}-01"})
        self.assertEqual(response.headers["X-Trace-ID"], trace_id)
        server = next(span for span in self.exporter.get_finished_spans() if span.kind == SpanKind.SERVER)
        self.assertEqual(server.parent.span_id, int(parent_id, 16))

    async def test_sql_error_span_ends_and_does_not_capture_bound_parameters(self):
        telemetry = self.telemetry("payment")
        db = Database(self.url, telemetry=telemetry)
        try:
            with telemetry.tracer.start_as_current_span("query"):
                async with db.engine.connect() as connection:
                    await connection.execute(text("SELECT :value"), {"value": "not-a-sql-attribute"})
                with self.assertRaises(Exception):
                    async with db.engine.connect() as connection:
                        await connection.execute(text("SELECT * FROM table_that_does_not_exist"))
        finally:
            await db.close()
        spans = [span for span in self.exporter.get_finished_spans() if span.attributes.get("db.system")]
        self.assertEqual(len(spans), 2)
        self.assertEqual(sum(span.status.status_code == StatusCode.ERROR for span in spans), 1)
        self.assertTrue(all("not-a-sql-attribute" not in str(span.attributes) for span in spans))

    async def test_actual_pool_wait_timeout_and_bounded_release(self):
        telemetry = self.telemetry("payment")
        db = Database(self.url, telemetry=telemetry)
        await db.engine.dispose()
        # Explicit test-only QueuePool: production uses asyncpg; default SQLite tests use NullPool.
        db.engine = create_async_engine(self.url, poolclass=AsyncAdaptedQueuePool,
                                        pool_size=1, max_overflow=0, pool_timeout=0.05)
        try:
            holder = asyncio.create_task(db.hold_for_lab(0.3))
            for _ in range(100):
                if db.engine.pool.checkedout() == 1:
                    break
                await asyncio.sleep(0.005)
            with self.assertRaises(PoolTimeout):
                await db.hold_for_lab(0.01)
            await holder
            self.assertEqual(db.engine.pool.checkedout(), 0)
            await db.hold_for_lab(0.01)
            self.assertEqual(db.engine.pool.checkedout(), 0)
            cancelled = asyncio.create_task(db.hold_for_lab(1))
            for _ in range(100):
                if db.engine.pool.checkedout() == 1:
                    break
                await asyncio.sleep(0.005)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            self.assertEqual(db.engine.pool.checkedout(), 0)
        finally:
            await db.close()

    async def test_control_pool_failure_is_not_counted_as_business_pool_timeout(self):
        telemetry = self.telemetry("payment")
        app = payment_app(database_url=self.url, telemetry=telemetry, lab_mode=True, lab_token="test-token")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://payment") as client:
            with patch("app.db.repositories.PaymentRepository.faults",
                       new=AsyncMock(side_effect=PoolTimeout("injected control pool timeout"))):
                response = await client.post("/payments", json={
                    "order_id": "ord_control", "payment_id": "pay_control", "amount_cents": 1})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["error"]["code"], "INTERNAL_ERROR")
        self.assertEqual(telemetry.registry.get_sample_value("db_pool_wait_timeouts_total", {"service_name": "payment"}), 0)


class EvidenceQueryTests(unittest.TestCase):
    def test_invalid_queries_are_rejected_before_network(self):
        def forbidden(request):
            self.fail("Invalid input reached network")
        now = datetime.now(timezone.utc)
        with EvidenceClient(transport=httpx.MockTransport(forbidden)) as client:
            for operation in [lambda: client.query_logs('order"} | malicious', now - timedelta(seconds=1), now),
                              lambda: client.query_logs("order", now, now),
                              lambda: client.query_logs("payment", now - timedelta(hours=2), now),
                              lambda: client.query_logs("order", now - timedelta(seconds=1), now, request_id='bad"id'),
                              lambda: client.get_trace("../bad"),
                              lambda: client.query_metrics("order", now - timedelta(seconds=1), now, "unknown"),
                              lambda: client.query_logs("order", now - timedelta(seconds=1), now, limit=1001),
                              lambda: client.query_logs("order", now - timedelta(seconds=1), now, limit=True),
                              lambda: window("order", datetime.now(), now)]:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    operation()

    def test_read_only_get_and_backend_json_are_preserved(self):
        captured = []
        def backend(request):
            captured.append(request)
            return httpx.Response(200, json={"status": "success", "data": {"result": []}})
        now = datetime.now(timezone.utc)
        with EvidenceClient(transport=httpx.MockTransport(backend)) as client:
            result = client.query_logs("payment", now - timedelta(seconds=10), now,
                                       request_id="request-1", event="db_pool_wait_timeout")
        self.assertEqual(captured[0].method, "GET")
        self.assertIn('request_id="request-1"', captured[0].url.params["query"])
        self.assertEqual(result, {"status": "success", "data": {"result": []}})
        self.assertEqual(log_rows(result), [])

    def test_metrics_trace_and_search_keep_backend_data_and_time_bounds(self):
        captured = []
        payload = {"resourceSpans": [{"resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": "order"}}]},
            "scopeSpans": [{"spans": [{"name": "POST /orders", "spanId": "1234567890abcdef"}]}]}]}

        def backend(request):
            captured.append(request)
            return httpx.Response(200, json=payload)

        end = datetime.now(timezone.utc)
        start = end - timedelta(seconds=30)
        trace_id = "1234567890abcdef1234567890abcdef"
        with EvidenceClient(transport=httpx.MockTransport(backend)) as client:
            self.assertEqual(client.query_metrics("order", start, end, "errors"), payload)
            self.assertEqual(client.get_trace(trace_id), payload)
            self.assertEqual(client.search_traces("payment", start, end), payload)
        self.assertTrue(all(request.method == "GET" for request in captured))
        self.assertEqual(float(captured[0].url.params["start"]), start.timestamp())
        self.assertEqual(float(captured[0].url.params["end"]), end.timestamp())
        self.assertEqual(captured[1].url.path, "/api/traces/" + trace_id)
        self.assertIn('resource.service.name = "payment"', captured[2].url.params["q"])
        self.assertEqual(trace_spans(payload), [{"service_name": "order", "name": "POST /orders", "spanId": "1234567890abcdef"}])

    def test_backend_failures_are_not_treated_as_empty_evidence(self):
        for response, error in [(httpx.Response(503, json={}), httpx.HTTPStatusError),
                                (httpx.Response(200, json={"status": "error", "errorType": "timeout"}), RuntimeError),
                                (httpx.Response(200, text="not-json"), ValueError)]:
            with self.subTest(error=error), EvidenceClient(
                    transport=httpx.MockTransport(lambda request: response)) as client:
                with self.assertRaises(error):
                    client.get_trace("1234567890abcdef1234567890abcdef")


if __name__ == "__main__":
    unittest.main()
