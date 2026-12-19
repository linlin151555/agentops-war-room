"""阶段 C 离线测试。仅使用模拟模型、工具和临时归档。"""

import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage

from agent.investigation import graph
from agent.scripts import compare_workflows as compare
from agent.storage import EvidenceStore
from agent.tests.fixtures import draft, incident

READY = all(find_spec(f"evaluation.{m}") for m in ("baseline", "evaluate"))
if READY:
    from evaluation import baseline, evaluate


def logs(*items):
    return SimpleNamespace(observations={"logs": list(items)}, evidence_id="ev_log", truncated=False)


def up(value):
    return SimpleNamespace(quality="observed", observations={"sample_count": 1, "minimum": value},
                           evidence_id="ev_up", truncated=False)


def row(event, rid="r1", **fields):
    return {"event": event, "request_id": rid, **fields}


@asynccontextmanager
async def connection(*args):
    yield object()


@unittest.skipUnless(READY, "等待完成阶段 C 两个模块")
class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.event = incident()
        self.enterContext(patch.object(compare, "EvidenceStore", side_effect=lambda: EvidenceStore(self.root)))
        self.enterContext(patch.object(graph, "open_mcp_client", connection))
        self.enterContext(patch.object(baseline, "open_mcp_client", connection))

    def test_delay_requires_same_request(self):
        data = {"http": logs(row("request_completed", status_code=504)),
                "order": logs(row("payment_timeout"))}
        for rid, ms, valid in [("r1", 4000, True), ("r2", 4000, False), ("r1", 3000, False)]:
            data["payment"] = logs(row("request_completed", rid, duration_ms=ms))
            self.assertEqual(baseline.decide(data, []).conclusion,
                             "likely_cause" if valid else "insufficient_evidence")

    def test_connection_requires_real_zero(self):
        data = {"http": logs(row("request_completed", status_code=503)),
                "connection": logs(row("payment_unavailable"))}
        for value in [None, 1, 0]:
            data["up"] = up(value)
            self.assertEqual(baseline.decide(data, []).conclusion,
                             "likely_cause" if value == 0 else "insufficient_evidence")

    def test_pool_and_normal(self):
        data = {"http": logs(row("request_completed", status_code=503)),
                "order": logs(row("payment_db_pool_timeout")), "pool": logs(row("db_pool_wait_timeout"))}
        self.assertIn("连接池", baseline.decide(data, []).summary)
        data = {"http": logs(row("request_completed", status_code=201)),
                "order": logs(row("order_completed", order_status="PAID")),
                "payment": logs(row("payment_completed", payment_status="SUCCEEDED")), "up": up(1)}
        for key, record in data.items():
            record.start, record.end = self.event.start, self.event.end
            record.kind = "metrics" if key == "up" else "logs"
            record.service_names = ["payment" if key in ("up", "payment") else "order"]
            record.quality, record.query = "observed", {}
        self.assertEqual(baseline.decide(data, []).conclusion, "no_anomaly_observed")
        self.assertEqual(baseline.decide(data, ["error"]).conclusion, "insufficient_evidence")
        self.assertEqual(baseline.decide({}, []).conclusion, "insufficient_evidence")

    async def test_rule_real_archive(self):
        async def fake(client, name, args, *, incident, store):
            metric = name == "query_metrics"
            event = args.get("event")
            data = {"sample_count": 1, "minimum": 1} if metric else {
                "logs": [row(event, status_code=504 if args["service_name"] == "order" else 200,
                             duration_ms=4010)]}
            return store.save(source="prometheus" if metric else "loki",
                              kind="metrics" if metric else "logs", service=args["service_name"],
                              start=incident.start, end=incident.end, query=args, payload=data,
                              summary="测试", observations=data, quality="observed")

        with patch.object(baseline, "call_evidence", fake):
            result = await compare.measure(self.event, "rule", execute=evaluate.execute)
        self.assertEqual(result["report_status"], "validated")
        self.assertEqual(result["conclusion"], "likely_cause")
        self.assertEqual((result["model_calls"], result["tool_attempts"]), (0, 4))
        self.assertEqual(result["verified_reference_count"], 3)

    async def test_all_tools_failed(self):
        with patch.object(baseline, "call_evidence", side_effect=RuntimeError()):
            result = await compare.measure(self.event, "rule", execute=evaluate.execute)
        self.assertEqual(result["stop_reason"], "tools_unavailable")
        self.assertEqual(len(result["tool_failures"]), 4)

    def test_budget_configuration(self):
        self.assertEqual(graph.DEFAULT_BUDGET, graph.SingleBudget(tools=7, rounds=3))
        for tools, rounds in [(0, 2), (6, 0), (9, 2), (5, 5), (True, 2), (5, 2.0)]:
            with self.subTest(tools=tools, rounds=rounds), self.assertRaises(ValueError):
                graph.SingleBudget(tools=tools, rounds=rounds)
        self.assertEqual(evaluate.limits("rule"), dict(tool_attempts=7, model_rounds=0, report_calls=0, seconds=180))
        for method, tools, rounds in (("single", 7, 3), ("multi", 7, 3)):
            self.assertEqual(evaluate.limits(method), {
                "tool_attempts": tools, "model_rounds": rounds, "report_calls": 1, "report_repairs": 1, "seconds": 180,
            })

    async def test_single_limits(self):
        async def metric(call, incident, store, client):
            args = call["args"]
            return store.save(source="prometheus", kind="metrics", service=args["service_name"],
                              start=incident.start, end=incident.end, query=args, payload={},
                              observations={"sample_count": 1}, quality="observed", summary="样本")

        for sizes, reason in [([8], "max_tool_calls"), ([1, 1, 1], "max_rounds"),
                              ([2, 3, 2], "max_tool_calls"), ([3, 4], "max_tool_calls")]:
            agent, report = AsyncMock(), AsyncMock()
            # 跨轮使用不同的实际查询，避免相同参数命中证据复用而测不到预算边界。
            queries = (
                {"service_name": service, "metric": name}
                for service in ("order", "payment")
                for name in ("up", "errors", "requests", "latency_p95")
            )
            agent.ainvoke.side_effect = [
                AIMessage(content="", tool_calls=[
                    {"name": "query_metrics", "args": next(queries), "id": f"m{i}-{j}"}
                    for j in range(n)]) for i, n in enumerate(sizes)]
            report.ainvoke.return_value = AIMessage(content=json.dumps({
                **draft(), "conclusion": "insufficient_evidence", "hypotheses": [], "findings": [],
            }))
            with patch.object(graph, "build_agent_model", return_value=agent), patch.object(
                graph, "build_model", return_value=report
            ), patch.object(graph, "run_mcp_tool", side_effect=metric) as tool:
                result = await compare.measure(self.event, "single", execute=evaluate.execute)
            self.assertEqual(tool.await_count, min(sum(sizes), 7))
            self.assertEqual(agent.ainvoke.await_count, len(sizes))
            self.assertEqual(report.ainvoke.await_count, 1)
            self.assertEqual(result["model_rounds"], len(sizes))
            self.assertEqual(result["model_calls"], len(sizes) + 1)
            self.assertEqual(result["tool_attempts"], tool.await_count)
            self.assertEqual(len(result["tool_errors"]), max(sum(sizes) - 7, 0))
            self.assertEqual(result["tool_failures"], [])
            self.assertEqual(result["stop_reason"], reason)
            self.assertEqual((graph.MAX_TOOLS, graph.MAX_ROUNDS), (7, 3))

    async def test_timeout_retains_progress(self):
        async def wait(event, trace):
            trace.emit("investigation_started")
            trace.progress.tool_attempts += 1
            await asyncio.sleep(5)
        with patch.object(compare, "DEADLINE_SECONDS", 0.03):
            result = await compare.measure(self.event, "rule", execute=wait)
        self.assertEqual((result["status"], result["tool_attempts"]), ("timed_out", 1))

    @patch.dict(os.environ, AGENT_MODEL_RETRY_ONCE="1")
    async def test_retry_is_separate_from_report_budget(self):
        async def run(event, method, *, execute):
            retries = 1 if method == "single" else 2
            return dict(status="completed", model_calls=4 + retries, model_rounds=3,
                        model_retries=retries, tool_attempts=7)

        with patch.object(evaluate, "measure", run):
            await evaluate.batch(self.root, self.event, repeats=1, offset=0, rule_only=False,
                                 start=True, selected=["01-single", "01-multi"])
        folder = self.root / "comparison"
        self.assertEqual(json.loads((folder / "01-single.json").read_bytes())["status"], "completed")
        self.assertEqual(json.loads((folder / "01-multi.json").read_bytes())["stop_reason"], "budget_violation")

    async def test_report_repair_has_one_separate_call(self):
        async def run(event, method, *, execute):
            repairs = 1 if method == "single" else 2
            return dict(status="completed", model_calls=4 + repairs, model_rounds=3,
                        report_repairs=repairs, tool_attempts=7)

        with patch.object(evaluate, "measure", run):
            await evaluate.batch(self.root, self.event, repeats=1, offset=0, rule_only=False,
                                 start=True, selected=["01-single", "01-multi"])
        folder = self.root / "comparison"
        self.assertEqual(json.loads((folder / "01-single.json").read_bytes())["status"], "completed")
        self.assertEqual(json.loads((folder / "01-multi.json").read_bytes())["stop_reason"], "budget_violation")

    async def test_rotation_resume_and_failure(self):
        calls = []

        async def run(event, method, *, execute):
            calls.append(method)
            if len(calls) == 2:
                raise ValueError("模拟一轮失败")
            return {"status": "completed", "model_calls": 0, "model_rounds": 0, "tool_attempts": 1}

        with patch.object(evaluate, "measure", run):
            for _ in range(2):
                code = await evaluate.batch(self.root, self.event, repeats=3, offset=0,
                                            rule_only=False, start=True)
                self.assertEqual(code, 1)
        self.assertEqual(calls, "rule single multi single multi rule multi rule single".split())
        self.assertEqual(len(list((self.root / "comparison").glob("0*.json"))), 9)

    def test_window_gate(self):
        folder = self.root / "c01"
        folder.mkdir()
        data = self.event.model_dump(mode="json")
        data["symptom"] = "请检查这个时间窗内的订单交易情况。"
        audit = {"status": "ready", "batch": self.root.name, "case": {"id": "c01", "action": "delay"},
                 "window": data, "payment_timeout_seconds": 3}
        (folder / "operator.json").write_text(json.dumps(audit))
        path = folder / "incident.json"
        path.write_text(json.dumps(data))
        self.assertEqual(evaluate.read_window(folder).model_dump(mode="json"), data)
        path.write_text(json.dumps({**data, "answer": "delay"}))
        with self.assertRaises(ValueError):
            evaluate.read_window(folder)
        path.write_text(json.dumps(data))
        audit["status"] = "not_reproduced"
        (folder / "operator.json").write_text(json.dumps(audit))
        with self.assertRaises(ValueError):
            evaluate.read_window(folder)
