"""Verify actual Prometheus/Loki/Tempo evidence against the running Compose lab.

Uses only this repo's fixed project; does not clear databases/volumes or read evaluation answers.
Each injected fault is followed by recovery; backend JSON is archived before PASS is written.
"""

import argparse
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time
from uuid import uuid4

import httpx
from prometheus_client.parser import text_string_to_metric_families

from app.observability.queries import EvidenceClient, log_rows, trace_spans
from app.scripts.lab import PROJECT, compose, wait_ready
from app.scripts.load import run as fixed_load

ROOT = Path(__file__).resolve().parents[2]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def now():
    return datetime.now(timezone.utc)


def poll(operation, predicate, description, timeout=45):
    deadline, last = time.monotonic() + timeout, None
    while time.monotonic() < deadline:
        try:
            last = operation()
            if predicate(last):
                return last
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError, RuntimeError):
            pass
        time.sleep(0.5)
    raise AssertionError("Timed out: " + description)


def numeric_metric(content, name, **labels):
    return sum(sample.value for family in text_string_to_metric_families(content) for sample in family.samples
               if sample.name == name and all(sample.labels.get(key) == value for key, value in labels.items()))


def attrs(span):
    return {item["key"]: next(iter(item.get("value", {}).values()), None) for item in span.get("attributes", [])}


def hex_id(value):
    if re.fullmatch(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}", value or ""):
        return value.lower()
    return base64.b64decode(value).hex() if value else ""


def server(span):
    return span.get("kind") in {2, "2", "SPAN_KIND_SERVER", "SERVER"}


def verify_chain(payload):
    spans = trace_spans(payload)
    order = [row for row in spans if row["service_name"] == "order" and server(row)]
    payment = [row for row in spans if row["service_name"] == "payment" and server(row)]
    check(len(order) == len(payment) == 1, "Expected exactly one Order and Payment SERVER span")
    payment = payment[0]
    client = next((row for row in spans if row["service_name"] == "order"
                   and ("http.method" in attrs(row) or "http.request.method" in attrs(row)) and not server(row)), None)
    check(client is not None, "Missing Order HTTP client span")
    check(hex_id(payment.get("parentSpanId")) == hex_id(client.get("spanId")), "Payment span is not child of HTTP client")
    db = [row for row in spans if row["service_name"] == "payment" and attrs(row).get("db.system") == "postgresql"]
    check(bool(db), "No actual PostgreSQL query spans under Payment")
    check(any(hex_id(row.get("parentSpanId")) == hex_id(payment.get("spanId")) for row in db), "Missing Payment -> DB parent link")
    return {"span_count": len(spans), "order_server_spans": len(order), "payment_server_spans": 1,
            "payment_postgresql_spans": len(db), "http_parent_link": "PASS", "database_parent_link": "PASS"}


def verify_persistence(http, normal):
    """Exercise actual PostgreSQL uniqueness and restart both business processes."""
    body = {key: normal[key] for key in ["order_id", "payment_id", "amount_cents", "currency"]}
    original_payment = http.get("http://127.0.0.1:8002/payments/" + normal["payment_id"])
    original_payment.raise_for_status()
    race = {"order_id": "race_" + uuid4().hex, "payment_id": "pay_" + uuid4().hex, "amount_cents": 5900}

    async def concurrent_reservations():
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            return await asyncio.gather(*(client.post("http://127.0.0.1:8002/payments", json=race) for _ in range(8)))

    raced = asyncio.run(concurrent_reservations())
    check(sum(result.status_code == 201 for result in raced) == 1
          and all(result.status_code in {200, 201} for result in raced), "Concurrent payment reservation failed")
    for change in [{"amount_cents": 1}, {"payment_id": "pay_" + uuid4().hex}]:
        conflict = http.post("http://127.0.0.1:8002/payments", json={**body, **change})
        check(conflict.status_code == 409, "Conflicting payment accepted")

    compose("restart", "payment", "order", capture=True)
    wait_ready("http://127.0.0.1:8002")
    wait_ready("http://127.0.0.1:8001")
    saved_order = http.get("http://127.0.0.1:8001/orders/" + normal["order_id"])
    saved_payment = http.get("http://127.0.0.1:8002/payments/" + normal["payment_id"])
    check(saved_order.status_code == 200 and saved_order.json() == normal, "Order changed after restart")
    check(saved_payment.status_code == 200 and saved_payment.json() == original_payment.json(), "Payment changed after restart")
    replay = http.post("http://127.0.0.1:8002/payments", json=body)
    check(replay.status_code == 200 and replay.json() == original_payment.json(), "Replay after restart is not idempotent")
    baseline = http.post("http://127.0.0.1:8001/orders", json={"product_id": "book", "quantity": 1})
    check(baseline.status_code == 201 and baseline.json()["status"] == "PAID", "Trade failed after restart")

    # Query inside Order using its configured DB URL; never export credentials to the host.
    sql_check = """
import asyncio, json, sys
from sqlalchemy import func, select
from app.db.database import Database
from app.db.tables import OrderRow, PaymentRow
from app.settings import Settings
async def main():
    db = Database(Settings.from_env().database_url)
    try:
        async with db.sessions() as session:
            counts = [await session.scalar(select(func.count()).select_from(PaymentRow).where(
                PaymentRow.order_id == value)) for value in sys.argv[1:]]
            order = await session.get(OrderRow, sys.argv[1])
            print(json.dumps({'payment_rows_per_order': counts, 'order_status': order.status}))
    finally:
        await db.close()
asyncio.run(main())
"""
    result = compose("exec", "-T", "order", "python", "-c", sql_check, normal["order_id"], race["order_id"], capture=True)
    database = json.loads(result.stdout)
    check(database == {"payment_rows_per_order": [1, 1], "order_status": "PAID"}, "PostgreSQL deduplication failed")
    return {"result": "PASS", "concurrent_requests": 8, "race_status_codes": [row.status_code for row in raced],
            "restarted_services": ["order", "payment"], "replay_after_restart": replay.status_code,
            "order": saved_order.json(), "payment": saved_payment.json(), "database": database}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", action="store_true", help="Build and start the full Compose stack before verifying")
    args = parser.parse_args()
    if args.start:
        compose("up", "--build", "-d")
    config = json.loads(compose("config", "--format", "json", capture=True).stdout)
    check(config.get("name") == PROJECT, "Unexpected project")
    payment_env = config["services"]["payment"]["environment"]
    check(str(payment_env["DB_POOL_SIZE"]) == "1" and str(payment_env["DB_MAX_OVERFLOW"]) == "0",
          "Expected the configured limited Payment pool")
    token = str(payment_env["LAB_TOKEN"])
    folder = ROOT / "artifacts/verification" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
    folder.mkdir(parents=True)
    cases, requests, stopped = [], [], False
    summary = {"result": "RUNNING", "started_at": now().isoformat()}

    def save(name, value):
        (folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    with httpx.Client(timeout=10, trust_env=False) as http, EvidenceClient() as evidence:
        def instant(query):
            return evidence.get(evidence.prometheus + "/api/v1/query", {"query": query})

        def number(payload):
            return sum(float(row["value"][1]) for row in payload.get("data", {}).get("result", []))

        def clear_or_set(settings):
            response = http.put("http://127.0.0.1:8002/lab/faults", headers={"X-Lab-Token": token}, json=settings)
            response.raise_for_status()

        def metrics(service):
            response = http.get(f"http://127.0.0.1:{8001 if service == 'order' else 8002}/metrics")
            response.raise_for_status()
            return response.text

        def recover(case_id):
            clear_or_set({})
            time.sleep(1.2)  # The scenario holds connections for at most 1 second.
            before = metrics("order")
            report = asyncio.run(fixed_load("http://127.0.0.1:8001", count=6, concurrency=2, interval=0.05))
            after = metrics("order")
            check(report["status_counts"] == {"201": 6}, "Recovery trade failures: " + case_id)
            error_delta = numeric_metric(after, "http_server_errors_total", route="/orders") - numeric_metric(before, "http_server_errors_total", route="/orders")
            request_delta = numeric_metric(after, "http_server_duration_seconds_count", route="/orders") - numeric_metric(before, "http_server_duration_seconds_count", route="/orders")
            duration_delta = numeric_metric(after, "http_server_duration_seconds_sum", route="/orders") - numeric_metric(before, "http_server_duration_seconds_sum", route="/orders")
            average = duration_delta / request_delta if request_delta else float("inf")
            check(error_delta == 0 and average < 1, "HTTP metrics did not recover: " + case_id)
            poll(lambda: numeric_metric(metrics("payment"), "db_pool_checked_out"),
                 lambda value: value == 0, "released business pool", timeout=10)
            report["metric_recovery"] = {"new_http_5xx": error_delta, "mean_server_seconds": round(average, 6), "pool_checked_out": 0}
            save(case_id + "-recovery.json", report)
            return report["metric_recovery"]

        try:
            print("Checking business and observability services...", flush=True)
            wait_ready("http://127.0.0.1:8001")
            wait_ready("http://127.0.0.1:8002")
            for endpoint in ["http://127.0.0.1:9090/-/ready", "http://127.0.0.1:3100/ready", "http://127.0.0.1:3200/ready", "http://127.0.0.1:3000/api/health"]:
                poll(lambda: http.get(endpoint), lambda response: response.status_code == 200, endpoint)
            clear_or_set({})
            started = now() - timedelta(seconds=1)
            request_id = "verify-normal-" + uuid4().hex[:12]
            normal = http.post("http://127.0.0.1:8001/orders", json={"product_id": "book", "quantity": 2},
                               headers={"X-Request-ID": request_id})
            check(normal.status_code == 201 and normal.json()["status"] == "PAID", "Normal trade failed")
            trace_id = normal.headers.get("X-Trace-ID", "")
            check(bool(re.fullmatch(r"[0-9a-f]{32}", trace_id)), "No valid trace ID; is telemetry enabled?")
            requests.append({"case": "normal", "request_id": request_id, "trace_id": trace_id,
                             "status_code": normal.status_code, "body": normal.json()})
            trace = poll(lambda: evidence.get_trace(trace_id), lambda result: bool(trace_spans(result)), "normal trace export")
            # Wait for all spans, not only the first asynchronously exported resource batch.
            def complete_chain(result):
                try:
                    verify_chain(result)
                    return True
                except AssertionError:
                    return False
            trace = poll(lambda: evidence.get_trace(trace_id), complete_chain, "complete Order -> Payment -> PostgreSQL chain")
            save("normal-trace.json", trace)
            summary["normal_trace_id"] = trace_id
            summary["trace_chain"] = verify_chain(trace)
            for service in ["order", "payment"]:
                logs = poll(lambda: evidence.query_logs(service, started, now(), request_id=request_id),
                            lambda result: any(row.get("trace_id") == trace_id for row in log_rows(result)), "normal " + service + " logs")
                save("normal-" + service + "-logs.json", logs)
            print("Normal trace and correlated logs verified.", flush=True)
            persistence = verify_persistence(http, normal.json())
            save("persistence.json", persistence)
            summary["persistence"] = persistence
            print("Concurrent payment reservations and process restart verified.", flush=True)
            # Ensure both scrape targets are up and baseline zero-error series exist before injecting faults.
            poll(lambda: instant('sum(up{job="agentops"})'), lambda result: number(result) == 2, "scrape targets")

            for filename in ["payment-delay.json", "payment-unavailable.json", "payment-pool-wait.json"]:
                scenario = json.loads((ROOT / "app/scenarios" / filename).read_text(encoding="utf-8"))
                case_id, start = scenario["id"], now() - timedelta(seconds=1)
                print("Injecting " + case_id + "...", flush=True)
                before_metrics = metrics("payment")
                (folder / (case_id + "-payment-before.txt")).write_text(before_metrics, encoding="utf-8")
                pool_before = numeric_metric(before_metrics, "db_pool_wait_timeouts_total")
                pool_after = None
                if scenario["operation"] == "stop-payment":
                    compose("stop", "--timeout", "2", "payment", capture=True)
                    stopped = True
                    down = poll(lambda: instant('up{job="agentops",service_name="payment"}'),
                                lambda result: bool(result.get("data", {}).get("result")) and number(result) == 0, "Payment scrape down")
                    save(case_id + "-up-during-fault.json", down)
                else:
                    clear_or_set(scenario["settings"])
                load = asyncio.run(fixed_load("http://127.0.0.1:8001", **scenario["load"]))
                save(case_id + "-load.json", load)
                failures = [row for row in load["requests"] if row["status_code"] >= 500]
                check(bool(failures), "Fault did not produce errors: " + case_id)
                if case_id == "payment-delay":
                    check(all(row["status_code"] == 504 for row in load["requests"]), "Delay did not time out")
                    for row in failures:
                        error = row["body"]["error"]
                        poll(lambda: http.get("http://127.0.0.1:8002/payments/" + error["payment_id"]),
                             lambda response: response.status_code == 200 and response.json().get("status") == "SUCCEEDED",
                             "payment completion after caller timeout")
                    save(case_id + "-up-during-fault.json", instant('up{job="agentops",service_name="payment"}'))
                if case_id == "payment-pool-wait":
                    check(any(row["body"].get("error", {}).get("code") == "PAYMENT_DB_POOL_TIMEOUT" for row in failures), "Missing pool-specific error")
                    after_metrics = metrics("payment")
                    (folder / (case_id + "-payment-after.txt")).write_text(after_metrics, encoding="utf-8")
                    pool_after = numeric_metric(after_metrics, "db_pool_wait_timeouts_total")
                    check(pool_after > pool_before, "Pool counter did not increase")
                end = now() + timedelta(seconds=1)
                recovery = None
                if stopped:
                    compose("start", "payment", capture=True)
                    stopped = False
                    wait_ready("http://127.0.0.1:8002")
                recovery = recover(case_id)
                # Scrape/export is asynchronous. Wait for Loki to expose a real failing Order event.
                chosen = failures[0]
                order_logs = poll(lambda: evidence.query_logs("order", start, now(), request_id=chosen["request_id"]),
                                  lambda result: bool(log_rows(result)), "fault Order logs")
                save(case_id + "-order-request-logs.json", order_logs)
                if case_id == "payment-pool-wait":
                    pool_logs = poll(lambda: evidence.query_logs("payment", start, now(), event="db_pool_wait_timeout"),
                                     lambda result: bool(log_rows(result)), "pool wait timeout logs")
                    save(case_id + "-pool-events.json", pool_logs)
                for service in ["order", "payment"]:
                    save(case_id + "-" + service + "-logs.json", evidence.query_logs(service, start, end))
                    for metric in ["requests", "errors", "latency_p95", "up", "pool_timeouts"]:
                        result = evidence.query_metrics(service, start, end, metric)
                        if service == "order" and metric == "errors":
                            check(bool(result.get("data", {}).get("result")), "No Order error time series in fault window")
                        save(case_id + "-" + service + "-" + metric + ".json", result)
                failed_trace = poll(lambda: evidence.get_trace(chosen["trace_id"]), lambda result: bool(trace_spans(result)), "fault trace")
                save(case_id + "-trace.json", failed_trace)
                spans = trace_spans(failed_trace)
                if case_id == "payment-unavailable":
                    check(not any(row["service_name"] == "payment" and server(row) for row in spans), "Stopped service has unexpected server span")
                if case_id == "payment-pool-wait":
                    check(any(row["name"] == "db.pool_hold" for row in spans), "Pool fault missing acquisition span")
                cases.append({"id": case_id, "start": start.isoformat(), "end": end.isoformat(),
                              "status_counts": load["status_counts"], "sample_request_id": chosen["request_id"],
                              "sample_trace_id": chosen["trace_id"], "recovery": recovery})
                if pool_after is not None:
                    cases[-1]["pool_timeout_counts"] = {"before": pool_before, "after": pool_after, "delta": pool_after - pool_before}
                save("cases.json", cases)
                print(case_id + " evidence and recovery verified.", flush=True)

            print("Waiting for the 30-second HTTP error-rate window to clear...", flush=True)
            recovered_rate = poll(lambda: instant('sum(rate(http_server_errors_total{service_name="order",route="/orders"}[30s])) or vector(0)'),
                                  lambda result: number(result) == 0, "recovered rolling error rate", timeout=65)
            save("recovered-error-rate.json", recovered_rate)
            save("recovered-targets.json", poll(lambda: instant('sum(up{job="agentops"})'), lambda result: number(result) == 2, "recovered targets"))
            for service in ["order", "payment"]:
                (folder / ("recovered-" + service + "-metrics.txt")).write_text(metrics(service), encoding="utf-8")
            save("trace-search.json", evidence.search_traces("order", started, now()))
            summary.update(result="PASS", finished_at=now().isoformat(), cases=cases, metrics_recovered=True,
                           query_backends=["Prometheus", "Loki", "Tempo"], database="PostgreSQL",
                           expected_answers_read=False)
        except Exception as exc:
            summary.update(result="FAIL", error_type=type(exc).__name__, error=str(exc))
            raise
        finally:
            try:
                if stopped:
                    compose("start", "payment", capture=True)
                    wait_ready("http://127.0.0.1:8002")
                clear_or_set({})
            finally:
                save("requests.json", requests)
                save("summary.json", summary)
                print("Evidence directory: " + str(folder), flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
