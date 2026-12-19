"""C4 接口与数据隔离测试。使用临时归档和模拟模型，不访问外部服务。"""

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.messages import AIMessage

from agent import mcp_client, mcp_server
from agent.investigation import graph, multi_graph, workflow
from agent.investigation.trajectory import InvestigationTrace, read_events
from agent.storage import EvidenceStore

READY = all(find_spec(f"evaluation.{name}") for name in ("replay", "robustness"))
if READY:
    from evaluation import baseline, replay, robustness


@unittest.skipUnless(READY, "等待完成 C4 教程模块")
class ReplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(mcp_client, "StdioServerParameters",
                                       side_effect=AssertionError("禁止启动真实 MCP")))
        self.enterContext(patch.object(mcp_server, "EvidenceClient",
                                       side_effect=AssertionError("禁止访问外部遥测")))

    @asynccontextmanager
    async def session(self, code, opener=mcp_client.open_mcp_client):
        incident, data = replay.snapshot(code)
        store = EvidenceStore(self.root)
        with mcp_client.use_backend(replay.backend_factory(data)):
            async with opener(incident, store) as client:
                async def query(name, **kwargs):
                    return await mcp_client.call_evidence(client, name, kwargs, incident=incident, store=store)

                yield query, store

    def test_aliases_and_single_variable(self):
        self.assertEqual(replay.snapshot("p0"), replay.snapshot("cf01"))
        self.assertEqual(replay.snapshot("f03"), replay.snapshot("c08"))
        event, data = replay.snapshot("p0")
        for code in ("p1", "p2"):
            other, payload = replay.snapshot(code)
            self.assertEqual(payload, data)
            self.assertNotEqual(other.symptom, event.symptom)
            self.assertEqual(other.model_copy(update={"symptom": event.symptom}), event)
        _, a = replay.snapshot("cf00")
        _, b = replay.snapshot("cf03")
        self.assertEqual(b["logs"]["payment"][0][1]["request_id"], "r2")
        b["logs"]["payment"][0][1]["request_id"] = "r1"
        self.assertEqual(a, b)
        with self.assertRaises(ValueError):
            replay.snapshot("unknown")

    async def test_limited_and_shared_entry(self):
        for module in (baseline, graph, multi_graph):
            async with self.session("c08", module.open_mcp_client) as (query, store):
                log = await query("query_logs", service_name="order")
                self.assertEqual(log.observations["logs"][0]["status_code"], 504)
                self.assertEqual(log.investigation_id, store.investigation_id)
                self.assertNotIn("c08", json.dumps(log.observations))
                for tool, args in [
                    ("query_logs", {"service_name": "order", "event": "payment_timeout"}),
                    ("query_logs", {"service_name": "payment"}),
                    ("query_metrics", {"service_name": "order"}),
                    ("search_traces", {"service_name": "order"}),
                ]:
                    self.assertEqual((await query(tool, **args)).quality, "empty")
                self.assertFalse(read_events(store.folder))

    async def test_filters_and_trace_ownership(self):
        async with self.session("cf01") as (query, store):
            with self.assertRaises(RuntimeError):
                await query("get_trace", trace_id=replay.TRACE)
            log = await query("query_logs", service_name="order", event="payment_timeout",
                              request_id="r1", trace_id=replay.TRACE, limit=1)
            self.assertEqual(log.observations["logs"][0]["event"], "payment_timeout")
            other = await query("query_logs", service_name="order", request_id="r2")
            self.assertEqual(other.quality, "empty")
            record = await query("get_trace", trace_id=replay.TRACE)
            self.assertEqual([s["duration_ms"] for s in record.observations["spans"]], [3001, 4020])
            self.assertTrue((store.folder / record.raw_ref).is_file())
        async with self.session("cf01") as (second, _):
            with self.assertRaises(RuntimeError):
                await second("get_trace", trace_id=replay.TRACE)

    async def test_fault_exposure(self):
        async with self.session("f02") as (query, store):
            await query("search_traces", service_name="order")
            self.assertEqual(read_events(store.folder), [])
            with self.assertRaises(RuntimeError):
                await query("get_trace", trace_id=replay.TRACE)
            self.assertEqual(read_events(store.folder)[0]["error_code"], "timeout")
        for code in ("f01", "f04"):
            async with self.session(code) as (query, store):
                with self.assertRaises(RuntimeError):
                    await query("query_logs", service_name="order")
                if code == "f01":
                    trace = await query("search_traces", service_name="order")
                    self.assertEqual(trace.quality, "observed")
                else:
                    with self.assertRaises(RuntimeError):
                        await query("query_metrics", service_name="payment")
                self.assertEqual(read_events(store.folder)[0]["event"], "replay_fault")

    async def test_f04_both_workflows_skip_report_model_after_collection(self):
        incident, data = replay.snapshot("f04")
        for method in ("single", "multi"):
            with self.subTest(method=method):
                store = EvidenceStore(self.root)
                trace = InvestigationTrace(store, method, "mcp")
                decision = Mock(ainvoke=AsyncMock(side_effect=[
                    AIMessage(content="", tool_calls=[
                        {"name": "query_logs", "args": {}, "id": "logs"},
                    ]),
                    AIMessage(content="结束调查"),
                ]))
                model = Mock(ainvoke=AsyncMock())
                model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="跳过"))
                with (
                    mcp_client.use_backend(replay.backend_factory(data)),
                    patch.object(graph, "build_agent_model", return_value=decision),
                    patch.object(graph, "build_model", return_value=model),
                    patch.object(workflow, "build_model", return_value=model),
                ):
                    _, state = await workflow.run_investigation(incident, trace=trace)
                model.ainvoke.assert_not_awaited()
                events = read_events(store.folder)
                self.assertFalse(any(e.get("role") == "report" for e in events))
                self.assertEqual((events[-1]["status"], events[-1]["stop_reason"]),
                                 ("failed", "tools_unavailable"))
                self.assertTrue(any(e["event"] == "replay_fault" for e in events))
                report = json.loads((store.folder / "report.json").read_bytes())
                self.assertEqual(report["report_status"], "validated")
                self.assertEqual(report["conclusion"], "insufficient_evidence")
                self.assertEqual(report["tool_errors"], state["tool_errors"])
                self.assertTrue(report["tool_errors"])
                self.assertTrue(report["missing_evidence"])
                self.assertEqual(report["model_calls"], events[-1]["model_calls"])
                self.assertEqual(report["model_calls"], sum(e["event"] == "model_started" for e in events))
                for key in ("findings", "hypotheses", "evidence_links"):
                    self.assertFalse(report[key])
                self.assertTrue((store.folder / "report.md").is_file())
                self.assertFalse((store.folder / "rejected_draft.json").exists())

    async def test_context_is_local(self):
        async def worker(code):
            event, data = replay.snapshot(code)
            store = EvidenceStore(self.root)
            with mcp_client.use_backend(replay.backend_factory(data)):
                await asyncio.sleep(0)
                async with mcp_client.open_mcp_client(event, store) as client:
                    result = await mcp_client.call_evidence(
                        client, "query_metrics", {"service_name": "order"}, incident=event, store=store)
                    return result.quality

        self.assertEqual(await asyncio.gather(worker("cf01"), worker("c08")), ["observed", "empty"])
        self.assertIsNone(mcp_client._backend.get())

    async def test_preview_and_reset(self):
        with patch.object(robustness, "OUTPUT", self.root), patch(
            "evaluation.evaluate.measure", new_callable=AsyncMock,
        ) as measure:
            self.assertEqual(await robustness.run("p0", "test"), 0)
            measure.assert_not_awaited()
            self.assertFalse(list(self.root.iterdir()))
            with patch.object(robustness, "batch", side_effect=RuntimeError()):
                with self.assertRaises(RuntimeError):
                    await robustness.run("cf03", "test")
            self.assertIsNone(mcp_client._backend.get())
