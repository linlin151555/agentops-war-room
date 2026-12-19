# 第一阶段 · 第 04/13 题【调查策略 · Multi 日志过滤】Multi 用一种超时事件筛查所有 Order 故障

# 一、理解问题

第 03 题解决了从 Tempo 搜索结果中选哪条链路、展开后能看到什么错误。第 04 题往前看一步，检查 Multi 在搜索 Trace 之前向 Loki 要了哪些日志。

[v1.0.0 评测](../agent/v1.0.0版本评测结果.md)中，Multi 在支付延迟组命中主因 3/4，停服和连接池等待组分别为 0/4。当时 Trace 候选也有问题，不能把所有失分都算在日志上。更直接的对照是 [03 补充复测](../agent/v1.0.0版本修复评测结果.md#036-补充复测trace-详情保留错误信息) 的两次调查。

| 案例 | 03 补充后的 Trace 详情 | Order 首查结果 | 本次希望找到的事件 |
|---|---|---|---|
| [c02 Multi 1](../../artifacts/investigations/inv_c8c79ea9bb114550a88fcf46b7f5911e/evidence.json) | 下游主机名解析失败 | 空 | `payment_unavailable` |
| [c03 Multi 2](../../artifacts/investigations/inv_e062b372f33f468a80f3418a08fec266/evidence.json) | 连接池等待超过 0.25 秒 | 空 | `payment_db_pool_timeout` |

两次报告都给出了 `likely_cause`，但只看报告会错过一个问题。模型从 Trace 中找到了线索，日志专家却没有交付一条能与该请求核对的业务事件。

# 二、分析当前代码

[experts.py](../../agent/investigation/experts.py) 原来根据入口服务预先选定事件。

```python
LOG_EVENTS = {"order": "payment_timeout", "payment": "db_pool_wait_timeout"}

service = run.tools.incident.service_name
event = LOG_EVENTS[service]
discovery = await run.query(
    "query_logs", {"service_name": service, "event": event, "limit": 20},
)
```

[查询客户端](../../app/observability/queries.py) 会把 event 写进 Loki 的过滤条件。以 c02 为例，连接失败发生在等待响应之前，Order 记的是 `payment_unavailable`。查询只允许 `payment_timeout`，这条日志在返回工具之前就被排除了。第 01、02 题的统计和取样只能处理已经返回的数据。

直接删掉过滤条件还有两个风险。Loki 按时间正序返回，若前 20 条都是正常请求，第 21 条之后的异常仍然看不到。原来的 `trace_ids` 又会收集所有带 ID 的日志，正常请求可能挤进候选，甚至阻止专家继续搜索 Tempo。

# 三、设计和修改代码

## 3.1 先看分布，再从异常中选请求

在 [experts.py](../../agent/investigation/experts.py) 删除 `LOG_EVENTS`，添加选择函数的导入，并更新 schemas 导入。

```python
from agent.investigation.selection import ERROR_EVENTS, failure_kind
from agent.schemas import MAX_LOG_ROWS, Evidence, IncidentCreate
```

保留原来的 `trace_ids`，在它后面加入以下函数并替换 `collect_logs_traces`。

```python
def failure_trace_ids(record: Evidence | None) -> list[str]:
    """每种明确异常选一条代表链路，缺少明确事件时再用状态信号。"""
    if record is None:
        return []
    events, statuses = {}, {}
    for row in model_evidence(record)["observations"].get("logs", []):
        kind = failure_kind(row)
        trace_id = row.get("trace_id")
        if kind and trace_id:
            group = events if kind in ERROR_EVENTS else statuses
            group.setdefault(kind, trace_id)
    return list(dict.fromkeys((events or statuses).values()))


async def collect_logs_traces(
    run: ExpertRun,
    task: PlannedTask,
    model: BaseChatModel | None,
) -> None:
    service = run.tools.incident.service_name
    if service == "order":
        query = {"service_name": service, "limit": MAX_LOG_ROWS}
        description = "Order 业务日志"
    else:
        query = {"service_name": service, "event": "db_pool_wait_timeout", "limit": 20}
        description = "db_pool_wait_timeout 日志"
    discovery = await run.query("query_logs", query)
    if discovery is None or discovery.quality == "empty":
        run.unresolved.append(f"未取得 {description}观测")

    candidates = (
        failure_trace_ids(discovery) if service == "order" else trace_ids(discovery, "logs")
    )
    if not candidates and not run.tools.disconnected:
        discovery = await run.query("search_traces", {"service_name": service})
        candidates = trace_ids(discovery, "traces")

    if (
        discovery is not None
        and candidates
        and run.tool_attempts < run.budget
        and not run.tools.disconnected
    ):
        trace_id = await choose_argument(
            run, model,
            tool_name="get_trace",
            argument="trace_id",
            values=candidates,
            role="你是 Logs/Traces 专家。只从本次发现的候选中选一条 Trace。",
            context={"question": task["question"], "discovery": model_evidence(discovery)},
        )
        detail = await run.query("get_trace", {"trace_id": trace_id})
        if detail is not None and detail.quality == "observed":
            return
    run.unresolved.append("未取得 Trace 详情")
```

Order 在同一次查询里最多读取 100 行，复用工具已有的 `event_counts` 和最多 12 条样本。第 22 行的异常现在有机会进入样本。达到 100 行时仍可能漏掉后面的请求，判断时要检查 `upstream_may_be_truncated`。Payment 入口沿用原过滤条件和 20 行上限。

候选只来自模型可见的日志，避免选择工具未授权展开的 ID。比如同一条链路既有 `payment_unavailable`，又以 503 结束，优先选能说明原因的事件。每种明确异常保留第一条带有效 ID 的链路，再去重。没有这类链路才考虑失败状态或 5xx。仅有正常日志时继续走第 03 题的 Tempo 搜索。

沿用 [原有补查规则](../../agent/investigation/multi_evidence.py)。发现支付失败事件后，满足条件时会触发 Payment up 查询。up 表示监控能否抓取服务，无法确认某笔支付是否等不到连接。按请求补查 Payment 日志留给第 05 题。

## 3.2 轻量验证和证据

[本地测试](../../agent/tests/test_multi_graph.py)模拟 Loki 先过滤、再按上限返回。每个故障样本均在 21 条正常记录后放入一条异常。以下是模拟结果，真实模型复测单独记录。

| 输入 | 修改前 | 修改后 |
|---|---|---|
| 连接失败 | 首查 0 条目标事件 | 1 条，展开对应 Trace |
| 连接池等待超时 | 首查 0 条目标事件 | 1 条，展开对应 Trace |
| 支付响应超时 | 1 条，仍限定单个事件 | 1 条，展开对应 Trace |
| 仅有正常请求 | 转到 Tempo | 仍转到 Tempo，未触发 Payment 补查 |

[修改前输出](../../artifacts/repair/04/before.txt)中第三个失败是检查查询是否仍绑定单一事件，原有支付超时能被找到。[修改后输出](../../artifacts/repair/04/after.txt)中 3 个测试方法均通过，包含 Loki 返回 503 时保留指标并说明日志缺失的检查。

## 3.3 真实模型复测

```powershell
.\venv\Scripts\python.exe -X utf8 -m evaluation.run_suite --baseline w820261218154313 --select c02:multi:1 --select c03:multi:2 --execute
```

基线采用 03 补充后的相同案例、方法和轮次，工具与采证预算均为 7/3。每次重建时间窗。打开 `artifacts/evaluation/<新批次>/comparison.json` 比较耗时和结论，再查 `artifacts/investigations/<调查ID>/evidence.json` 中的事件计数、样本和展开的 Trace ID。先确认两种事件是否分别命中、链路是否对应，再看 `report.md` 有没有引用证据，最后按原标准评分。
