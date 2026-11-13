"""Per-application metrics and tracing. Never put request/order IDs in metric labels."""

import os
import time

from fastapi import Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import event


EXCLUDED = {"/health", "/ready", "/metrics", "/docs", "/redoc", "/openapi.json", "/lab/faults"}


def instrument_engine(engine, telemetry):
    """SQLAlchemy async engines expose sync_engine events; no global monkey patch."""
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def before(conn, cursor, statement, parameters, context, executemany):
        operation = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else "SQL"
        context.agentops_span = telemetry.tracer.start_span(operation, kind=SpanKind.CLIENT, attributes={
            "db.system": engine.dialect.name, "db.name": engine.url.database or "",
            "db.operation": operation, "db.statement": statement,
        })

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def after(conn, cursor, statement, parameters, context, executemany):
        span = getattr(context, "agentops_span", None)
        if span:
            span.end()
            context.agentops_span = None

    @event.listens_for(engine.sync_engine, "handle_error")
    def error(exception_context):
        context = exception_context.execution_context
        span = getattr(context, "agentops_span", None)
        if span:
            span.record_exception(exception_context.original_exception)
            span.set_status(Status(StatusCode.ERROR))
            span.end()
            context.agentops_span = None


class Telemetry:
    def __init__(self, service: str, *, provider=None):
        self.service = service
        self.registry = CollectorRegistry()
        self.owns_provider = provider is None
        enabled = os.getenv("TELEMETRY_ENABLED", "0") == "1"
        if provider is not None:
            self.provider = provider
        elif enabled:
            self.provider = TracerProvider(resource=Resource.create({
                "service.name": service, "service.version": "0.3.0", "deployment.environment.name": "local-lab",
            }))
            endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318").rstrip("/")
            self.provider.add_span_processor(BatchSpanProcessor(
                OTLPSpanExporter(endpoint=endpoint + "/v1/traces", timeout=2),
                schedule_delay_millis=500, max_export_batch_size=64,
            ))
        else:
            self.provider = trace.NoOpTracerProvider()
        self.tracer = self.provider.get_tracer("agentops")
        self.requests = Counter("http_server_requests_total", "Completed business HTTP requests",
                                ["service_name", "method", "route", "status_code"], registry=self.registry)
        self.errors = Counter("http_server_errors_total", "Business HTTP responses with status >= 500",
                              ["service_name", "method", "route"], registry=self.registry)
        self.duration = Histogram("http_server_duration_seconds", "Business HTTP response duration",
                                  ["service_name", "method", "route"], registry=self.registry,
                                  buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10))
        self.in_flight = Gauge("http_server_in_flight", "Active business requests", ["service_name"], registry=self.registry)
        self.pool_timeouts = Counter("db_pool_wait_timeouts_total", "Payment requests failing SQLAlchemy pool checkout",
                                     ["service_name"], registry=self.registry)
        self.pool_timeouts.labels(service).inc(0)
        self.pool_acquire = Histogram("lab_db_pool_acquire_seconds", "Checkout wait during the explicit lab hold operation",
                                      ["service_name", "result"], registry=self.registry,
                                      buckets=(0.001, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 3))
        self.pool_in_use = Gauge("db_pool_checked_out", "Connections checked out in the business pool",
                                 ["service_name"], registry=self.registry)

    def install(self, app):
        app.state.telemetry = self

        @app.get("/metrics", include_in_schema=False)
        async def metrics():
            return Response(generate_latest(self.registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

        # Added last: surrounds the common logging middleware, so its logs see the active span.
        app.add_middleware(RequestTelemetryMiddleware, telemetry=self)

    def close(self):
        if self.owns_provider and isinstance(self.provider, TracerProvider):
            self.provider.force_flush(timeout_millis=2000)
            self.provider.shutdown()


class RequestTelemetryMiddleware:
    def __init__(self, app, telemetry: Telemetry):
        self.app, self.telemetry = app, telemetry

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in EXCLUDED:
            return await self.app(scope, receive, send)
        telemetry = self.telemetry
        method, started, status_code = scope["method"], time.perf_counter(), 500
        headers = {key.decode("latin1"): value.decode("latin1") for key, value in scope.get("headers", [])}
        parent = TraceContextTextMapPropagator().extract(headers)
        with telemetry.tracer.start_as_current_span(method, context=parent, kind=SpanKind.SERVER,
                                                    attributes={"http.request.method": method, "url.path": scope["path"]}) as span:
            telemetry.in_flight.labels(telemetry.service).inc()

            async def observe_send(message):
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                    context = span.get_span_context()
                    if context.is_valid:
                        message["headers"] = [*message.get("headers", []),
                                              (b"x-trace-id", f"{context.trace_id:032x}".encode())]
                await send(message)

            try:
                await self.app(scope, receive, observe_send)
            finally:
                route = getattr(scope.get("route"), "path", "__unmatched__")
                span.update_name(f"{method} {route}")
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                labels = (telemetry.service, method, route)
                telemetry.requests.labels(*labels, str(status_code)).inc()
                telemetry.errors.labels(*labels).inc(int(status_code >= 500))
                telemetry.duration.labels(*labels).observe(time.perf_counter() - started)
                telemetry.in_flight.labels(telemetry.service).dec()
