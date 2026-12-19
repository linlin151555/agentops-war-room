"""第 03 题：回放已有 Tempo 响应，负载记录只用于事后评分。"""
import asyncio
import json
import logging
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
from agent.tests.fixtures import incident as test_incident, log_payload
from app.observability.queries import EvidenceClient


def read(path):
    return json.loads(path.read_bytes())


def key(value):
    return value.lower().zfill(32)


async def replay(folder, trial):
    run = read(folder / "comparison" / f"{trial:02d}-multi.json")
    archive = ROOT / run["investigation_id"]
    old, = [r for r in read(archive / "evidence.json").values() if r["kind"] == "trace_search"]
    raw = (archive / old["raw_ref"]).read_bytes()
    if sha256(raw).hexdigest() != old["raw_sha256"]:
        raise ValueError(f"Tempo 归档哈希不匹配 {archive}")
    incident = IncidentCreate.model_validate(read(folder / "incident.json"))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=raw))
    with TemporaryDirectory() as directory:
        store = EvidenceStore(Path(directory))
        server = build_server(store, incident.start, incident.end,
                              client_factory=lambda: EvidenceClient(transport=transport))
        async with Client(server) as client:
            result = await call_evidence(client, "search_traces", old["query"],
                                         incident=incident, store=store)
    obs = model_evidence(result)["observations"]
    shown = obs["traces"]
    # 在工具返回之后才读取实验答案，避免排序逻辑接触故障标签。
    report = Path(read(folder / "operator.json")["sample"]["report"])
    failures = {key(r["trace_id"]) for r in read(report)["requests"] if r["status_code"] == 503}
    rows = json.loads(raw)["traces"]
    available = failures & {key(r["traceID"]) for r in rows}
    def counts(items):
        return (sum(r.get("rootTraceName") == "POST /orders" for r in items),
                len(failures & {key(r["trace_id"]) for r in items}))
    before = counts(old["observations"]["traces"])
    post, hits = counts(shown)
    check = (len(shown) == 5 and obs["candidate_count"] == len(rows) == 20
             and obs["possibly_truncated"] and post > 0 and hits == min(5, len(available))
             and result.raw_sha256 == old["raw_sha256"])
    print(f"{folder.name} Multi {trial} | POST/503: {before} -> {(post, hits)} | "
          f"503 in raw: {len(available)}/{len(failures)} | shown: {len(shown)}/{len(rows)} | "
          f"{'PASS' if check else 'FAIL'} | {old['raw_ref']}")
    return post > 0, hits > 0, check


async def check_visibility():
    """模拟日志关联与未展示候选，确认排序不会扩大 get_trace 权限。"""
    incident = test_incident()
    linked = "a" * 32
    candidates = [{"traceID": f"{i:032x}", "rootTraceName": "POST /orders",
                   "durationMs": 100} for i in range(1, 7)]
    candidates.append({"traceID": linked})
    def respond(request):
        if request.url.path == "/loki/api/v1/query_range":
            return httpx.Response(200, json=log_payload({
                "event": "payment_timeout", "trace_id": linked, "request_id": "r1",
            }))
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": candidates})
        raise AssertionError("未展示的候选不应触发后端查询")

    with TemporaryDirectory() as directory:
        store = EvidenceStore(Path(directory))
        server = build_server(store, incident.start, incident.end,
                              client_factory=lambda: EvidenceClient(transport=httpx.MockTransport(respond)))
        async with Client(server) as client:
            kwargs = dict(incident=incident, store=store)
            await call_evidence(client, "query_logs", {"service_name": "order"}, **kwargs)
            result = await call_evidence(client, "search_traces", {"service_name": "order"}, **kwargs)
            shown = model_evidence(result)["observations"]["traces"]
            ids = [r["trace_id"] for r in shown]
            # 此处有意触发拒绝，避免 MCP 将预期异常打印成报错堆栈。
            previous = logging.root.manager.disable
            try:
                logging.disable(logging.ERROR)
                blocked = await client.call_tool("get_trace", {"trace_id": candidates[5]["traceID"]})
            finally:
                logging.disable(previous)
            return (blocked.is_error and ids == [linked] + [r["traceID"] for r in candidates[:4]]
                    and shown[0].get("matches_failure_log") is True
                    and shown[0].get("has_error") is None)


async def main():
    suite = read(ROOT.parent / "evaluation" / "w820261216205143" / "suite.json")
    results = [await replay(Path(suite[case]["folder"]), trial)
               for case, repeats in (("c02", 3), ("c03", 3), ("c05", 1), ("c06", 1))
               for trial in range(1, repeats + 1)]
    print("Trials with POST / with verified 503 / passed:", *map(sum, zip(*results)))
    visible = await check_visibility()
    print("Synthetic link, stable ties and hidden ID:", "PASS" if visible else "FAIL")
    return int(not visible or not all(r[2] for r in results))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
