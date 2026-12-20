"""Run disposable HTTP services against a fresh, loopback-only PostgreSQL container."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import httpx
import uvicorn
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from agent.config import PROJECT_ROOT
from agent.schemas import BUSINESS_EVENTS, now_utc
from agent.storage import json_bytes, write_atomic
from app import order, payment
from app.common import JsonFormatter, request_id_context
from app.db.repositories import PaymentRepository
from app.observability.telemetry import Telemetry
from app.scripts.load import run
from evaluation.prepare import SYMPTOM, paid

ROOT = PROJECT_ROOT / "artifacts/evaluation/v120"
CASES = json.loads((PROJECT_ROOT / "app/scenarios/v120.json").read_bytes())
BASE = 0.6
SLOW = """SELECT count(*) FROM probe a CROSS JOIN probe b
          WHERE md5(a.id::text || ':' || b.id::text) = md5('1:1')"""
FAST = "SELECT count(*) FROM probe a CROSS JOIN probe b WHERE a.id=1 AND b.id=1"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def postgres():
    name = "agentops-v120-" + uuid4().hex
    password = secrets.token_hex(16)
    def docker(*args):
        return subprocess.check_output(["docker", *args], text=True).strip()

    docker("run", "--rm", "-d", "--name", name, "-p", "127.0.0.1::5432",
           "-e", "POSTGRES_PASSWORD=" + password, "postgres:17.6")
    try:
        port = int(docker("port", name, "5432/tcp").split(":")[-1])
        url = f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{port}/postgres"
        for _ in range(60):
            if not subprocess.call(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1",
                                    "-U", "postgres"], stdout=subprocess.DEVNULL):
                break
            time.sleep(.5)
        else:
            raise RuntimeError("PostgreSQL not ready")
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True,
                       cwd=PROJECT_ROOT, env={**os.environ, "DATABASE_URL": url})
        yield url
    finally:
        docker("stop", "-t", "3", name)


@asynccontextmanager
async def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False,
                                              timeout_graceful_shutdown=12))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("HTTP startup failed")
                    await asyncio.sleep(.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.logs = {"order": [], "payment": []}
        self.exporters = {}

    def emit(self, record):
        row = json.loads(self.format(record))
        if row["event"] in BUSINESS_EVENTS and row.get("path") != "/metrics":
            ts = int(datetime.fromisoformat(row["timestamp"]).timestamp() * 1e9)
            self.logs[record.name].append([str(ts), row])

    def telemetry(self, name):
        provider = TracerProvider(shutdown_on_exit=False)
        exporter = self.exporters[name] = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        return Telemetry(name, provider=provider)

    def traces(self):
        traces = {}
        for service, exporter in self.exporters.items():
            for s in exporter.get_finished_spans():
                tid = f"{s.context.trace_id:032x}"
                span = dict(name=s.name, spanId=f"{s.context.span_id:016x}", traceId=tid,
                            kind="SPAN_KIND_" + s.kind.name, startTimeUnixNano=str(s.start_time),
                            endTimeUnixNano=str(s.end_time))
                if s.parent:
                    span["parentSpanId"] = f"{s.parent.span_id:016x}"
                code = s.attributes.get("http.response.status_code")
                if code:
                    span["attributes"] = [{"key": "http.response.status_code", "value": {"intValue": code}}]
                traces.setdefault(tid, []).append({
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                    "scopeSpans": [{"spans": [span]}]})
        return traces


class Probe:
    mode = "normal"

    def __init__(self, observer):
        self.observer = observer
        self.samples = {}

    async def observe(self, pid):
        for _ in range(40):
            row = await self.observer.fetchrow("""
                SELECT wait_event_type, cardinality(pg_blocking_pids(pid)) AS blockers
                FROM pg_stat_activity WHERE pid=$1 AND state='active'
                AND (query LIKE 'UPDATE payments%' OR query LIKE 'SELECT count(*) FROM probe%')
            """, pid)
            if row:
                return dict(row)
            await asyncio.sleep(.01)
        raise RuntimeError("Missing active statement")

    def repository(self):
        probe = self

        class ExperimentRepository(PaymentRepository):
            async def finish(self, payment_id, status):
                mode = probe.mode
                if mode in ("delay", "steady"):
                    await asyncio.sleep(.95 if mode == "delay" else .12)
                if mode not in ("row_lock", "slow_sql", "index"):
                    return await super().finish(payment_id, status)
                rid = request_id_context.get()
                lock = mode == "row_lock"
                async with self.db.engine.begin() as conn:
                    await conn.execute(text("SET LOCAL statement_timeout='10s'"))
                    pid = await conn.scalar(text("SELECT pg_backend_pid()"))
                    query = ("UPDATE payments SET status=:status WHERE payment_id=:id AND status='PENDING'"
                             if lock else FAST if mode == "index" else SLOW)
                    sample = probe.samples[rid] = dict(connection_acquired=True,
                                                       db_operation="UPDATE" if lock else "SELECT")
                    if not lock:
                        plan = await conn.scalar(text("EXPLAIN (FORMAT JSON) " + query))
                        sample["plan_node"] = plan[0]["Plan"]["Plans"][0]["Plans"][0]["Node Type"]
                        sample["plan"] = plan
                    async with probe.observer.transaction():
                        if lock:
                            await probe.observer.execute("SET LOCAL idle_in_transaction_session_timeout='5s'")
                            await probe.observer.fetchval(
                                "SELECT payment_id FROM payments WHERE payment_id=$1 FOR UPDATE", payment_id)
                        started = time.perf_counter()
                        work = asyncio.create_task(conn.execute(text(query), {"id": payment_id, "status": status}))
                        try:
                            if mode != "index":
                                await asyncio.sleep(.08)
                                observed = await probe.observe(pid)
                                sample.update(db_wait_event_type=observed["wait_event_type"] or "none",
                                              blocking_sessions=observed["blockers"])
                                if lock:
                                    await asyncio.sleep(.85)
                        except BaseException:
                            work.cancel()
                            await asyncio.gather(work, return_exceptions=True)
                            raise
                    result = await work
                    sample["db_duration_ms"] = round(1000 * (time.perf_counter() - started), 2)
                    require((result.rowcount if lock else result.scalar()) == 1, "Unexpected SQL result")
                if lock:
                    return await self.get(payment_id)
                return await super().finish(payment_id, status)
        return ExperimentRepository


async def window(url, observer, mode, capture):
    probe = Probe(observer)
    timeout = .05 if mode == "short_timeout" else BASE
    with patch.object(payment, "PaymentRepository", probe.repository()):
        pay = payment.create_app(database_url=url, pool_size=1, max_overflow=0, pool_timeout=.15,
                                 telemetry=capture.telemetry("payment"))
    start = now_utc()
    async with serve(pay) as endpoint:
        client = order.create_app(database_url=url, payment_url=endpoint, payment_timeout=timeout,
                                  telemetry=capture.telemetry("order"))
        async with serve(client) as address:
            up = {}
            async with httpx.AsyncClient(trust_env=False) as scraper:
                for service, base in (("order", address), ("payment", endpoint)):
                    response = await scraper.get(base + "/metrics")
                    response.raise_for_status()
                    up[service] = [[now_utc().timestamp(), "1"]]

            async def send(action, expected):
                probe.mode = action
                row = (await run(address, 1, 1, 0))["requests"][0]
                valid = paid(row) if expected == 201 else row.get("body", {}).get("error", {}).get("code") == (
                    "PAYMENT_TIMEOUT" if expected == 504 else "PAYMENT_DB_POOL_TIMEOUT")
                require(row["status_code"] == expected and valid,
                        f"{action} expected {expected}, got {row['status_code']}")
                return row

            async def pool():
                async with pay.state.db.engine.connect():
                    return await send("pool", 503)

            if mode in ("mixed", "delay"):
                rows = [await send("delay", 504)]
                if mode == "mixed":
                    rows.append(await pool())
            elif mode == "pool":
                rows = [await pool()]
            else:
                rows = [await send("steady" if mode == "short_timeout" else mode,
                                   201 if mode in ("steady", "normal", "index") else 504)]
        # Uvicorn drains the downstream operation after Order has timed out.
    end = now_utc()
    for _, row in capture.logs["order"]:
        if row["event"] in ("payment_timeout", "order_completed"):
            row["payment_timeout_ms"] = round(timeout * 1000)
    for _, row in capture.logs["payment"]:
        if row["event"] == "request_completed":
            sample = probe.samples.get(row["request_id"], {})
            row.update({k: v for k, v in sample.items() if k != "plan"})
    for result in rows:
        rid = result["request_id"]
        events = {r["event"]: r for _, r in capture.logs["payment"] if r["request_id"] == rid}
        require("db_pool_wait_timeout" in events if result["status_code"] == 503 else
                events.get("payment_completed", {}).get("payment_status") == "SUCCEEDED",
                "Payment telemetry incomplete")
        if mode == "short_timeout":
            require(timeout * 1000 < events["request_completed"]["duration_ms"] < BASE * 1000,
                    "Payment latency outside control limits")
        require(any(r["request_id"] == rid and r.get("status_code") == result["status_code"]
                    for _, r in capture.logs["order"]), "Order telemetry incomplete")
        if mode in ("row_lock", "slow_sql"):
            s = probe.samples[rid]
            require(s["db_duration_ms"] > timeout * 1000 and
                    (s["db_wait_event_type"] == "Lock" and s["blocking_sessions"] > 0
                     if mode == "row_lock" else s["db_wait_event_type"] != "Lock" and not s["blocking_sessions"]),
                    "Database observation mismatch")
    if mode == "mixed":
        capture.logs["payment"].append([str(int(end.timestamp()*1e9)), dict(
            timestamp=end.isoformat(), event="db_pool_wait_timeout", request_id="load-" + uuid4().hex[:8] + "-0000")])
    incident = dict(service_name="order", symptom=SYMPTOM, start=start.isoformat(), end=end.isoformat())
    return dict(incident=incident, logs=capture.logs, traces=capture.traces(), up=up), dict(
        rows=rows, samples=probe.samples, timeout_ms=round(timeout * 1000))


async def capture_all(url, folder):
    observer = await asyncpg.connect(url.replace("+asyncpg", ""))
    try:
        await observer.execute("CREATE TABLE probe(id int PRIMARY KEY); "
                               "INSERT INTO probe SELECT generate_series(1,1800); ANALYZE probe")
        for code, mode in CASES.items():
            for trial in range(1, 4):
                target = folder / f"{code}-{trial}"
                target.mkdir()
                control = {"slow_sql": "index", "short_timeout": "steady"}.get(mode, "normal")
                checks = {}
                for action in ([control, "delay", "pool"] if mode == "mixed" else [control]):
                    before, checks[action] = await collect(url, observer, action)
                snapshot, audit = await collect(url, observer, mode)
                if mode == "short_timeout":
                    snapshot["incident"]["start"] = before["incident"]["start"]
                    snapshot["traces"].update(before["traces"])
                    for service in ("payment", "order"):
                        for key in ("logs", "up"):
                            snapshot[key][service] = before[key][service] + snapshot[key][service]
                _, checks["recovery"] = await collect(url, observer, control)
                write_atomic(target / "operator.json", json_bytes(dict(mode=mode, checks=checks, **audit)))
                write_atomic(target / "snapshot.json", json_bytes(snapshot))
                print(target.name, [r["status_code"] for r in audit["rows"]], flush=True)
    finally:
        await observer.close()


async def collect(url, observer, mode):
    capture = Capture()
    with patch.object(logging.getLogger("order"), "handlers", [capture]), \
         patch.object(logging.getLogger("payment"), "handlers", [capture]):
        return await window(url, observer, mode, capture)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.parse_args()
    folder = ROOT / uuid4().hex[:10]
    folder.mkdir(parents=True)
    print(folder, flush=True)
    with postgres() as url:
        asyncio.run(capture_all(url, folder))
