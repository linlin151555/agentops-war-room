"""No external models. Optional integration checks on newly recorded windows."""
import asyncio
from contextlib import nullcontext
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from agent.mcp_client import call_evidence, open_mcp_client, use_backend
from agent.schemas import IncidentCreate
from agent.storage import EvidenceStore, json_bytes, write_atomic
from evaluation.baseline import decide
from evaluation.v120.run import Backend, CASES, EXTRA, ROOT, inputs, investigate, require


class Cases(unittest.TestCase):
    def test_only_new(self):
        self.assertEqual(list(CASES), ["c09", "c10", "c11", "c12", "c13"])
        self.assertEqual(len(EXTRA), 5)

    def test_threshold_is_request_scoped(self):
        def logs(**item):
            return SimpleNamespace(observations={"logs": [item]}, evidence_id="ev_1")
        records = dict(http=logs(request_id="a", status_code=504),
                       payment=logs(request_id="a", event="request_completed", duration_ms=150))
        for rid, limit, expected in (("b", 50, False), ("a", 50, True), ("a", 150, False),
                                     ("a", -1, False), ("a", True, False), ("a", None, False)):
            records["order"] = logs(request_id=rid, event="payment_timeout", payment_timeout_ms=limit)
            self.assertEqual(decide(records, []).conclusion == "likely_cause", expected)


async def verify(folder):
    manifest = {}
    for name, data in inputs(folder):
        incident = IncidentCreate.model_validate(data["incident"])
        rule = json.loads((folder / name / "rule.json").read_bytes())
        require(rule["status"] == "completed" and not rule["model_calls"] and
                not rule["tool_errors"] and not rule["tool_failures"], name)
        store = EvidenceStore()
        with use_backend(lambda store: nullcontext(Backend(data, store))):
            async with open_mcp_client(incident, store) as client:
                async def query(tool, **kwargs):
                    item = await call_evidence(client, tool, kwargs, incident=incident, store=store)
                    return item.observations
                orders = await query("query_logs", service_name="order")
                payments = await query("query_logs", service_name="payment")
                up = await query("query_metrics", service_name="payment", metric="up")
                traces = await query("search_traces", service_name="order")
                require(bool(up["sample_count"]) == (name != "metrics_empty"), name)
                require(bool(traces["traces"]) == (name != "trace_missing"), name)
                for trace in traces["traces"]:
                    detail = await query("get_trace", trace_id=trace["trace_id"])
                    require(detail["spans"], name)
        rows = payments["logs"]
        if name.startswith("c09"):
            require(any(r.get("blocking_sessions") and r.get("db_wait_event_type") == "Lock"
                        for r in rows), name)
        elif name.startswith("c10"):
            require(any(r.get("blocking_sessions") == 0 and r.get("plan_node") == "Seq Scan"
                        and r["db_duration_ms"] > 600 for r in rows), name)
        elif name.startswith("c11"):
            require({r.get("payment_timeout_ms") for r in orders["logs"]} >= {50, 600}, name)
        elif name.startswith("c12"):
            def ids(logs, event):
                return {r["request_id"] for r in logs if r["event"] == event}
            pool = ids(rows, "db_pool_wait_timeout")
            require(len(pool) == 2 and len(pool & ids(orders["logs"], "payment_db_pool_timeout")) == 1
                    and not pool & ids(orders["logs"], "payment_timeout"), name)
        elif name.startswith("c13"):
            require(rule["conclusion"] == "no_anomaly_observed", name)
        elif name in ("mismatch", "logs_missing"):
            require(rule["conclusion"] == "insufficient_evidence", name)
        elif name == "tail":
            require(any(r.get("status_code") == 504 for r in orders["logs"]), name)

        draft = dict(conclusion="insufficient_evidence", summary="需要进一步核验。", findings=[],
                     hypotheses=[], missing_evidence=["需要进一步核验。"], recommendations=[])
        fake = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(text=json.dumps(draft))))
        with patch("evaluation.v120.run.build_model", return_value=fake):
            check = await investigate(data, "fixed", rule["projection"])
            fake.ainvoke.assert_awaited_once()
            require(check["status"] == "completed" and check["evidence_ids"] == rule["evidence_ids"], name)
        manifest[name] = dict(window=data["incident"], source="perturbation" if name in EXTRA else "capture",
                              digest=rule["snapshot"], rule=rule["investigation_id"], check=store.investigation_id)
        print(name, "OK", flush=True)
    write_atomic(folder / "windows.json", json_bytes(manifest))


if __name__ == "__main__":
    batch, = sys.argv[1:]
    if len(batch) != 10 or any(c not in "abcdef0123456789" for c in batch):
        raise ValueError("Invalid batch")
    asyncio.run(verify(ROOT / batch))
