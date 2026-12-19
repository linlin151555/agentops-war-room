"""用 v1.0.0 两份本地 Loki 归档复测问题 01，无需启动服务。"""

import asyncio
import json
from collections import Counter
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
from app.observability.queries import EvidenceClient


async def replay(case, investigation_id, evidence_id, events, statuses):
    folder = ROOT / investigation_id
    old = json.loads((folder / "evidence.json").read_bytes())[evidence_id]
    raw = (folder / old["raw_ref"]).read_bytes()
    if sha256(raw).hexdigest() != old["raw_sha256"]:
        raise ValueError(f"{case} 原始响应哈希不匹配")
    incident = IncidentCreate(service_name="order", start=old["start"],
                              end=old["end"], symptom=case)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=raw))
    with TemporaryDirectory() as directory:
        store = EvidenceStore(Path(directory))
        server = build_server(store, incident.start, incident.end,
                              client_factory=lambda: EvidenceClient(transport=transport))
        async with Client(server) as client:
            result = await call_evidence(client, "query_logs", old["query"],
                                         incident=incident, store=store)
        obs = model_evidence(result)["observations"]

    expected = {
        "event_counts": events, "status_code_counts": statuses,
        "matched_rows": sum(events.values()), "returned_rows": 50,
        "upstream_may_be_truncated": old["query"]["limit"] == 50,
        "display_truncated": True, "possibly_truncated": True,
    }
    before = old["observations"]["logs"]
    checks = {key: obs.get(key) == value for key, value in expected.items()}
    checks["same_samples"] = obs["logs"] == before and len(before) == 12
    checks["same_response"] = result.raw_sha256 == old["raw_sha256"]
    failed = [key for key, ok in checks.items() if not ok]
    print(json.dumps({
        "case": case, "source": str(folder / old["raw_ref"]),
        "sample_events_before": Counter(row["event"] for row in before),
        "sample_statuses_before": Counter(str(row["status_code"]) for row in before
                                          if "status_code" in row),
        "expected": expected, "actual": {key: obs.get(key) for key in expected},
        "failed": failed, "result": "FAIL" if failed else "PASS",
    }, indent=2))
    return not failed


async def main():
    fault = await replay(
        "c03 Single 2", "inv_9cfa70191e5742cd9c9f682211cd59d8", "ev_1e5d35e63773fcde5f9b0ae9",
        {"order_created": 8, "request_completed": 17, "order_completed": 1,
         "payment_db_pool_timeout": 7}, {"200": 9, "201": 1, "503": 7},
    )
    normal = await replay(
        "c07 Single 1", "inv_346167fdad3a49c18acf35789733e306", "ev_e5f28f07e89364371d0610f3",
        {"order_created": 6, "request_completed": 19, "order_completed": 6},
        {"200": 13, "201": 6},
    )
    return 0 if fault and normal else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
