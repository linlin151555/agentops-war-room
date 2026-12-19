"""第 02 题。离线复用第 01 题的两份 Order 首查响应，检查模型真正看到的明细。"""

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from mcp import Client

from agent.investigation.projection import model_evidence
from agent.mcp_client import call_evidence
from agent.mcp_server import build_server
from agent.schemas import IncidentCreate
from agent.storage import ROOT, EvidenceStore
from agent.tests.fixtures import log_payload
from app.observability.queries import EvidenceClient


async def query(old, raw):
    incident = IncidentCreate(service_name="order", start=old["start"], end=old["end"],
                              symptom="请检查这个时间窗内的订单交易情况。")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=raw))
    with TemporaryDirectory() as folder:
        store = EvidenceStore(Path(folder))
        server = build_server(store, incident.start, incident.end,
                              client_factory=lambda: EvidenceClient(transport=transport))
        async with Client(server) as client:
            result = await call_evidence(client, "query_logs", old["query"],
                                         incident=incident, store=store)
        return model_evidence(result)["observations"]


def metrics(rows):
    failures = {r["request_id"] for r in rows if r.get("request_id") and
                (r["event"] == "payment_db_pool_timeout" or r.get("status_code") == 503)}
    paid = {r["request_id"] for r in rows if r.get("order_status") == "PAID"}
    created = {r["request_id"] for r in rows if r.get("status_code") == 201}
    return len(failures), len(paid), len(paid & created)


async def main():
    cases = [
        ("c03", "inv_48f51dde3da743b08f513b631b94ad1a", "ev_4c61f50aa5ef9cfc5c713544", (7, 1, 1)),
        ("c07", "inv_1c93116f5fbd421092c65625ad25804b", "ev_6883ee71952e00ccdd25b325", (0, 6, 6)),
    ]
    ok = True
    print("Metrics: unique failure IDs, PAID IDs, paired PAID + 201 IDs")
    for case, inv, eid, expected in cases:
        folder = ROOT / inv
        old = json.loads((folder / "evidence.json").read_bytes())[eid]
        raw = (folder / old["raw_ref"]).read_bytes()
        if sha256(raw).hexdigest() != old["raw_sha256"]:
            raise ValueError(f"{case} 归档哈希不匹配")
        before = old["observations"].copy()
        after = await query(old, raw)
        previous, rows = before.pop("logs"), after.pop("logs")
        passed = (before == after and len(rows) == 12 and metrics(rows) == expected
                  and [r["timestamp"] for r in rows] == sorted(r["timestamp"] for r in rows))
        print(case, eid, metrics(previous), "->", metrics(rows), "summary_equal", before == after,
              "PASS" if passed else "FAIL")
        ok &= passed

    # 仅用于测试取样逻辑的合成顺序，不计入真实评测。
    inputs = [{"event": "order_completed", "order_status": "PAID", "request_id": "ok"},
              {"event": "request_completed", "status_code": 201, "request_id": "ok"}]
    inputs += [{"event": "order_created", "request_id": str(i)} for i in range(12)]
    inputs += [{"event": "payment_timeout", "request_id": "a"} for _ in range(12)]
    inputs += [{"event": "payment_unavailable", "request_id": "b"},
               {"event": "request_completed", "status_code": 504, "request_id": "c"}]
    sample = (await query(old, json.dumps(log_payload(*inputs)).encode()))["logs"]
    passed = len(sample) == 12 and {"ok", "a", "b", "c"} <= {r["request_id"] for r in sample}
    print("Synthetic tail errors and repeated ID:", "PASS" if passed else "FAIL")
    return 0 if ok and passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
