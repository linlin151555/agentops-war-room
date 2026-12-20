import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage

from agent.investigation.reporting import DraftIssue, validate_draft
from agent.scripts import replay_repair
from agent.scripts.replay_report import prepare_replay
from agent.storage import EvidenceStore, json_bytes
from agent.tests.fixtures import START, END, draft, incident, log_payload, metric_payload


class ClaimSupportTests(unittest.TestCase):
    def setUp(self):
        self.store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))

    def logs(self, service, *rows, **stats):
        return self.store.save(
            source="loki", kind="logs", service=service, start=START, end=END,
            query={"service_name": service}, payload=log_payload(*rows), summary="日志",
            quality="observed", observations={"logs": list(rows), **stats})

    def check(self, text, *records, other=(), summary=False):
        proposal = draft()
        proposal["findings"] = [dict(statement="已查询" if summary else text,
                                     evidence_ids=[r.evidence_id for r in records])]
        if summary:
            proposal["summary"] = text
        return validate_draft(self.store, dict(
            report_draft=json.dumps(proposal), tool_errors=[],
            evidence={r.evidence_id: r for r in (*records, *other)}))

    def rejected(self, text, *records, **kwargs):
        with self.assertRaises(DraftIssue) as exc:
            self.check(text, *records, **kwargs)
        issue = exc.exception.detail
        self.assertEqual(issue["code"], "unsupported_claim")
        self.assertEqual(issue["path"], "summary" if kwargs.get("summary") else "findings[0].statement")

    def test_cross_service_requires_cited_matching_positive_timing(self):
        order = self.logs("order", dict(event="payment_timeout", request_id="r1", timestamp=START.isoformat()))
        def payment(rid, at):
            return self.logs("payment", dict(event="request_completed", request_id=rid,
                                             duration_ms=4100, timestamp=at.isoformat()))
        good = payment("r1", END)
        text = "Payment 服务处理耗时超过 Order 等待上限"
        self.rejected(text, order, other=[good])
        self.rejected(text, good, other=[order])
        self.rejected(text, order, payment("r2", END))
        self.rejected("Payment 晚于 Order 超时结束", order, payment("r1", START))
        self.check(text, order, good)
        self.check("缺少下游耗时，无法判断 Payment 响应超过 Order 等待上限", order)

    def test_payment_success_needs_business_event_for_named_request(self):
        http = self.logs("payment", dict(event="request_completed", status_code=201, request_id="r1"))
        paid = self.logs("payment", dict(event="payment_completed", payment_status="SUCCEEDED", request_id="r2"))
        self.rejected("支付成功", http, summary=True)
        self.rejected("r1 支付成功", http, paid)
        self.rejected("R1 支付成功", paid, other=[http])
        self.check("r2 支付成功", http, paid)
        self.check("HTTP 201 不能证明支付成功", http)
        self.check("支付成功或失败未知", http)

    def test_trace_server_status_in_route_name_and_end_order(self):
        spans = [dict(service_name="order", name="POST /orders HTTP 504", kind="SPAN_KIND_SERVER",
                      duration_ms=3001, endTimeUnixNano="4001000000"),
                 dict(service_name="payment", name="POST /payments", kind="SPAN_KIND_SERVER",
                      duration_ms=4020, endTimeUnixNano="5020000000")]
        trace = self.store.save(source="tempo", kind="trace", service="order", start=START, end=END,
            query={"trace_id": "1" * 32}, payload={"spans": spans}, summary="链路", quality="observed",
            observations={"spans": spans})
        self.check("Payment 响应结束晚于 Order 超时", trace)
        trace.observations["spans"][0]["http_status_code"] = 201
        self.rejected("Payment 响应结束晚于 Order 超时", trace)

    def test_pool_events_and_ownership_are_separate(self):
        upstream = self.logs("order", dict(event="payment_db_pool_timeout", request_id="r1"))
        downstream = self.logs("payment", dict(event="db_pool_wait_timeout", request_id="r1", pool_size=1))
        response = self.logs("payment", dict(event="request_completed", request_id="r1", duration_ms=1020))
        self.rejected("数据库连接池等待超时", response)
        self.rejected("两侧均记录连接池等待超时", upstream)
        self.check("两侧均记录连接池等待超时", upstream, downstream)
        self.rejected("R1 占用唯一连接处理约 1.02 秒", downstream, response)
        self.rejected("请求持有连接 1 秒", response)
        self.check("连接池等待超时，缺少记录，不能判断谁持有连接", downstream)
        success = self.logs("payment", dict(event="payment_completed", request_id="r2", payment_status="SUCCEEDED"))
        self.check("r2 支付成功，其余请求因连接池等待超时返回 503，Order 记录 payment_db_pool_timeout",
                   upstream, downstream, success, summary=True)

    def test_pool_range_replaces_previous_request_and_requires_every_event(self):
        payment = self.logs("payment", dict(event="payment_completed", request_id="r1", payment_status="SUCCEEDED"),
                            *(dict(event="db_pool_wait_timeout", request_id=f"r{i}") for i in range(2, 9)))
        for separator in ("-", "–", "～", "至"):
            self.check(f"R1 支付成功，期间并发的 R2{separator}R8 触发 db_pool_wait_timeout", payment)
        self.rejected("R1-R8 触发 db_pool_wait_timeout", payment)
        self.rejected("R2-R9 触发 db_pool_wait_timeout", payment)
        self.rejected("R1 支付成功，R2-R8 触发 db_pool_wait_timeout，R1 独占连接", payment)

    def test_scrape_failure_is_not_a_per_request_cause(self):
        up = self.store.save(source="prometheus", kind="metrics", service="payment",
            start=START, end=END, query={"metric": "up"}, payload=metric_payload("0", "1"),
            quality="observed", summary="抓取", observations={"minimum": 0, "maximum": 1, "sample_count": 2})
        failed = self.logs("order", dict(event="payment_unavailable", request_id="r1"))
        self.rejected("Payment 服务不可用", up)
        self.rejected("Payment 服务不可用", failed)
        self.check("Payment 服务可能不可用", up, failed)
        self.check("抓取失败，无法确认与支付不可达相关", up, failed)
        self.rejected("抓取失败，可能与支付不可达相关，但不能证明停服", up, failed)
        self.rejected("所有请求均正常", up)

    def test_display_rows_and_duration_scope(self):
        log = self.logs("order", dict(event="request_completed", request_id="r1", status_code=503, duration_ms=295),
                        dict(event="request_completed", request_id="r2", status_code=503, duration_ms=299),
                        returned_rows=8, matched_rows=6, display_truncated=True)
        self.rejected("Order 展示8/匹配6行", log)
        self.check("Order 展示2行", log)
        self.rejected("三笔订单均为503，耗时295～299毫秒", log)
        self.check("三笔订单均为503，其中可见两笔耗时295～299毫秒", log)


class ClaimReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_archived_report_and_only_repairs_rejected_claims(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = EvidenceStore(root / "investigations")
        row = dict(event="request_completed", request_id="r1", status_code=201)
        rec = store.save(source="loki", kind="logs", service="payment", start=START, end=END,
                         query={}, payload=log_payload(row), summary="支付", quality="observed",
                         observations={"logs": [row]})
        report = dict(draft(rec.evidence_id), investigation_id=store.investigation_id,
                      report_status="validated", incident=incident().model_dump(mode="json"), tool_errors=[])
        (store.folder / "report.json").write_bytes(json_bytes(report))
        folder = root / "repair" / "report-facts" / "batch" / "expanded"
        prepare_replay(store, folder)
        path = folder / store.investigation_id / "report.json"
        model = AsyncMock()
        model.ainvoke.return_value = AIMessage(content=json.dumps(draft("E1")))
        with patch.object(replay_repair, "ROOT", root / "investigations"):
            path.write_bytes(json_bytes(report))
            unchanged = await replay_repair.run_case(path, root / "accepted", model)
            self.assertEqual(unchanged["model_calls"], 0)
            model.ainvoke.assert_not_awaited()
            report["findings"][0]["statement"] = "支付成功"
            path.write_bytes(json_bytes(report))
            repaired = await replay_repair.run_case(path, root / "fixed", model)
            self.assertEqual(repaired["before"]["code"], "unsupported_claim")
            self.assertEqual(repaired["repair"]["status"], "accepted")
            self.assertEqual(repaired["model_calls"], 1)
            self.assertEqual(path.read_bytes(), json_bytes(report))
            model.ainvoke.return_value = AIMessage(content=replay_repair.archived_draft(report, {"E1": rec.evidence_id}))
            rejected = await replay_repair.run_case(path, root / "still_bad", model)
            self.assertEqual(rejected["repair"]["status"], "rejected")
            self.assertEqual(rejected["status"], "fallback")
            self.assertEqual(rejected["model_calls"], 1)
