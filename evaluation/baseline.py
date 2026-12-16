"""固定查询规则。只读 MCP，不访问案例配置或评分答案。"""

from agent.investigation.reporting import Finding, Hypothesis, ReportDraft
from agent.investigation.trajectory import trace_call
from agent.mcp_client import call_evidence, open_mcp_client


WAIT_MS = 3000  # 冻结的 Order 等待上限，来自主栈公开配置


def rows(records, key):
    record = records.get(key)
    return record.observations.get("logs", []) if record else []


def ids(records, key, **fields):
    return {
        row["request_id"] for row in rows(records, key)
        if row.get("request_id") and all(row.get(k) == v for k, v in fields.items())
    }


def decide(records, errors):
    """对同一请求取交集。缺字段、空结果、不同请求都不能补成正证据。"""
    def report(conclusion, text, *keys, missing=()):
        refs = [records[k].evidence_id for k in keys if k in records]
        hypotheses = []
        if conclusion == "likely_cause":
            hypotheses.append(Hypothesis(explanation=text, evidence_ids=refs, confidence="medium"))
        return ReportDraft(
            conclusion=conclusion, summary=text,
            findings=[Finding(statement=text, evidence_ids=refs)] if refs else [],
            hypotheses=hypotheses, missing_evidence=list(missing), recommendations=[],
        )

    up = records.get("up")
    stats = up.observations if up and up.quality == "observed" else {}
    minimum = stats.get("minimum") if stats.get("sample_count", 0) > 0 else None
    timeout = ids(records, "http", status_code=504)
    failed = ids(records, "http", status_code=503)
    if timeout and not failed:
        slow = {
            r["request_id"] for r in rows(records, "payment")
            if r.get("request_id") and r.get("event") == "request_completed"
            and isinstance(r.get("duration_ms"), (int, float))
            and r["duration_ms"] > WAIT_MS
        }
        matched = timeout & ids(records, "order", event="payment_timeout") & slow
        if matched:
            return report("likely_cause",
                          f"{min(matched)} 的 Order 等待超时，关联 Payment 响应超过 3 秒，可能为支付响应延迟。",
                          "http", "order", "payment")
    elif failed and not timeout:
        pool = failed & ids(records, "order", event="payment_db_pool_timeout")
        pool &= ids(records, "pool", event="db_pool_wait_timeout")
        unavailable = failed & ids(records, "connection", event="payment_unavailable")
        if pool and not unavailable:
            return report("likely_cause", f"{min(pool)} 两端均记录 Payment 数据库连接池等待超时。",
                          "http", "order", "pool")
        if unavailable and not pool and minimum == 0:
            return report("likely_cause",
                          f"{min(unavailable)} 连接 Payment 失败，窗口内 up 出现 0，可能为 Payment 不可用。",
                          "http", "connection", "up")
    else:
        paid = ids(records, "order", event="order_completed", order_status="PAID")
        success = ids(records, "payment", event="payment_completed", payment_status="SUCCEEDED")
        created = ids(records, "http", status_code=201)
        statuses = [r.get("status_code") for r in rows(records, "http")]
        if (created and created == paid == success and minimum == 1 and not errors
                and all(s in (200, 201) for s in statuses)
                and not any(r.truncated for r in records.values())):
            return report("no_anomaly_observed",
                          f"可见的 {len(paid)} 笔订单与支付均成功，Payment 抓取正常。",
                          "http", "order", "payment", "up")

    return report("insufficient_evidence", "当前窗口无法可靠区分故障原因或确认健康。",
                  missing=["需核对同一请求的 Order 错误、Payment 耗时或连接池事件，以及有效 up 样本。",
                           *errors])


async def run_rule(incident, trace, tool_limit):
    trace.emit("investigation_started")
    records, errors = {}, []
    async with open_mcp_client(incident, trace.store) as client:
        async def query(key, service, **params):
            if trace.progress.tool_attempts >= tool_limit:
                raise RuntimeError("tool_budget_exhausted")
            name = "query_metrics" if "metric" in params else "query_logs"
            trace.progress.tool_attempts += 1
            try:
                with trace_call(trace, "tool", node=key, tool_name=name) as event:
                    record = await call_evidence(
                        client, name, {"service_name": service, **params},
                        incident=incident, store=trace.store,
                    )
                    records[key] = record
                    event.update(status=record.quality, evidence_id=record.evidence_id,
                                 raw_ref=record.raw_ref)
            except Exception as exc:
                errors.append(f"{key}: {type(exc).__name__}")

        await query("http", "order", event="request_completed")
        await query("up", "payment", metric="up")
        if ids(records, "http", status_code=504):
            await query("order", "order", event="payment_timeout")
            await query("payment", "payment", event="request_completed")
        elif ids(records, "http", status_code=503):
            await query("pool", "payment", event="db_pool_wait_timeout")
            await query("order", "order", event="payment_db_pool_timeout")
            await query("connection", "order", event="payment_unavailable")
        else:
            await query("order", "order", event="order_completed")
            await query("payment", "payment", event="payment_completed")

    draft = decide(records, errors)
    return {
        "incident": incident, "evidence": {r.evidence_id: r for r in records.values()},
        "tool_attempts": trace.progress.tool_attempts, "tool_errors": errors,
        "model_rounds": 0, "model_calls": 0, "report_draft": draft.model_dump_json(),
    }