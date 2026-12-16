"""为一次调查构造固定的合成遥测，复用项目的 MCP 服务与归档。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from agent.investigation.trajectory import append_event
from agent.schemas import IncidentCreate, now_utc
from app.observability.queries import valid_id


START = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
END = START + timedelta(seconds=15)
NS = int(START.timestamp()) * 1_000_000_000
TRACE = "1" * 32
PROMPTS = {
    "p0": "请检查这个时间窗内的订单交易情况。",
    "p1": "麻烦帮我排查一下这段时间的订单请求。",
    "p2": "请分析该时段订单服务的运行情况，并说明依据。",
}
# 同一输入只生成一次，评分端可按别名查找。
ALIASES = {"p0": "cf01", "f03": "c08"}
VARIANTS = ("cf01", "cf00", "cf02", "cf03", "c08", "f01", "f02", "f04", "p1", "p2")


def snapshot(code):
    code = ALIASES.get(code, code)
    if code not in VARIANTS:
        raise ValueError("未知回放变体")
    incident = IncidentCreate(service_name="order", start=START, end=END,
                              symptom=PROMPTS.get(code, PROMPTS["p0"]))
    full = code not in {"c08", "cf00", "cf02", "cf03"}
    logs = {"order": [], "payment": []}

    def log(service, ms, event, **fields):
        item = {"timestamp": (START + timedelta(milliseconds=ms)).isoformat(),
                "event": event, "request_id": "r1", **fields}
        if full:
            item["trace_id"] = TRACE
        logs[service].append([str(NS + ms * 1_000_000), item])

    if code != "c08":
        log("order", 4000, "payment_timeout", order_status="PAYMENT_UNKNOWN")
    log("order", 4001, "request_completed", status_code=504)
    if full or code in {"cf00", "cf03"}:
        log("payment", 5020, "request_completed", status_code=200, duration_ms=4020,
            request_id="r2" if code == "cf03" else "r1")

    spans = []
    if full:
        for service, name, ms, sid in (
            ("order", "POST /orders HTTP 504", 3001, "a" * 16),
            ("payment", "POST /payments", 4020, "b" * 16),
        ):
            span = {"name": name, "spanId": sid, "traceId": TRACE,
                    "kind": "SPAN_KIND_SERVER", "startTimeUnixNano": str(NS + 10**9),
                    "endTimeUnixNano": str(NS + (1000 + ms) * 1_000_000)}
            if service == "payment":
                span["parentSpanId"] = "a" * 16
            spans.append({"resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service}}
            ]}, "scopeSpans": [{"spans": [span]}]})

    faults = {"f01": "query_logs", "f02": "get_trace", "f04": "*"}
    return incident, {"logs": logs, "spans": spans, "up": full, "fault": faults.get(code)}


class ReplayBackend:
    def __init__(self, data, store):
        self.data = data
        self.store = store

    def check(self, tool, start=START, end=END):
        if (start, end) != (START, END):
            raise ValueError("回放窗口不匹配")
        if self.data["fault"] not in (tool, "*"):
            return
        timeout = self.data["fault"] == "get_trace"
        append_event(self.store, {
            "event": "replay_fault", "tool_name": tool,
            "timestamp": now_utc().isoformat(), "investigation_id": self.store.investigation_id,
            "error_code": "timeout" if timeout else "unavailable",
        })
        if timeout:
            raise TimeoutError("Trace detail timeout")
        raise RuntimeError("Telemetry unavailable")

    def query_logs(self, service, start, end, *, request_id, trace_id, event, limit):
        self.check("query_logs", start, end)
        if request_id is not None:
            valid_id(request_id)
        if trace_id is not None:
            valid_id(trace_id, trace_id=True)
        if event is not None:
            valid_id(event)
        filters = {"request_id": request_id, "trace_id": trace_id, "event": event}
        values = [
            [ts, json.dumps(row, ensure_ascii=False)]
            for ts, row in self.data["logs"][service]
            if all(v is None or row.get(k) == v for k, v in filters.items())
        ][:limit]
        return {"status": "success", "data": {"result": [{"values": values}] if values else []}}

    def query_metrics(self, service, start, end, metric):
        self.check("query_metrics", start, end)
        result = []
        if self.data["up"] and metric == "up":
            result = [{"metric": {"service_name": service}, "values": [[START.timestamp(), "1"]]}]
        return {"status": "success", "data": {"resultType": "matrix", "result": result}}

    def search_traces(self, service, start, end):
        self.check("search_traces", start, end)
        return {"traces": [{"traceID": TRACE, "rootServiceName": "order"}]
                if self.data["spans"] else []}

    def get_trace(self, trace_id):
        self.check("get_trace")
        if not self.data["spans"] or trace_id != TRACE:
            raise ValueError("未知 Trace")
        return {"resourceSpans": self.data["spans"]}


def backend_factory(data):
    def create(store):
        return nullcontext(ReplayBackend(data, store))
    return create