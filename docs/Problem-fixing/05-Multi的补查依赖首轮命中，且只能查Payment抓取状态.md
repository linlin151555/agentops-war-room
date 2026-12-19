# 第一阶段 · 第 05/13 题【调查策略 · Multi 补查决策】Multi 的补查依赖首轮命中，且只能查 Payment 抓取状态

# 一、理解问题

## 1.1 同样返回 503，下一步应该查什么？

[第 04 题复测](../agent/v1.0.0版本修复评测结果.md#04-multi-用一种超时事件筛查所有-order-故障)中，两轮都找到了失败订单，都补查了 Payment 的 up。两次补查的价值却不同。

| 案例 | 首轮已经知道什么 | 补查取得什么 | 还缺什么 |
|---|---|---|---|
| [c02 Multi 1](../../artifacts/investigations/inv_88d799079a4648ab9a20d142a47a3b74/evidence.json) | Order 有 4 条 payment_unavailable，展开的一笔出现主机名解析失败 | Payment 的 11 个采样中最低为 0 | 已覆盖该案例要求的两类信号，具体抓取失败原因仍待核实 |
| [c03 Multi 2](../../artifacts/investigations/inv_3488e34286814704b157af72092aa757/evidence.json) | Order 有 7 条 payment_db_pool_timeout，一笔调用在 Payment 内等待连接超时 | Payment 的 9 个采样全部为 1 | 同一请求在 Payment 侧的 db_pool_wait_timeout 日志 |

up 反映监控能否抓到数据。Payment 可以正常响应监控，同时没有空闲数据库连接处理支付。c03 中，即使再查一次 up，也无法确认哪一笔支付等不到连接。

## 1.2 没有查到 Order 事件，调查就该结束吗？

[第 03 题补充复测](../../artifacts/investigations/inv_e062b372f33f468a80f3418a08fec266/evidence.json)中，Order 的日志查询为空，但 Trace 里已经能看到 Payment 的 db.pool_hold 等待超时。这个错误和链路 ID 足以发起一次有针对性的核对。第 04 题扩大了首查范围，仍可能遇到日志截断、缺失或工具失败。

# 二、分析当前代码

## 2.1 原来的补查有两道限制

修改前，[补查规划](../../agent/investigation/multi_evidence.py)只遍历 Order 日志。找到 payment_timeout、payment_unavailable 或 payment_db_pool_timeout 之一就立刻返回同一种计划。若三种事件都没出现，即使已经展开失败的 Trace，也不会安排 Payment 补查。

[计划结构](../../agent/investigation/multi_state.py)只允许指标专家查询 up，[执行节点](../../agent/investigation/multi_graph.py)也只会读取 metric 参数。单独改变判断条件，执行节点仍然无法向日志工具传递请求标识。

## 2.2 为什么需要核对同一笔请求？

c03 同一窗口有 8 笔订单，其中 7 笔失败、1 笔成功。若只按时间查询 Payment，可能拿到另一笔订单的记录。即使两边都有池等待超时，也不能据此认定它们属于同一笔交易。订单与支付之间共享的 Trace ID 或请求 ID 可以用来核对。

# 三、设计修改方案

## 3.1 把一次补查用在最缺的证据上

| 已有线索 | 选择的补查 | 希望回答的问题 |
|---|---|---|
| Order 连接 Payment 失败 | 同窗 Payment up | 是否同时有监控抓取失败？ |
| Order 报池等待超时，或 Payment 链路明确显示池等待超时 | 同一请求的 Payment db_pool_wait_timeout | 支付服务是否记录了这笔请求等待连接失败？ |
| Order 等待响应超时 | 同一请求的 Payment 业务日志 | 下游是否继续执行，何时结束？ |
| 仅发现订单接口 503 或 504，原因尚不明确 | 同一链路的 Payment 业务日志 | 下游是否留下可以区分原因的记录？ |

优先使用已展开链路对应的业务事件。缺少匹配事件时，从 Trace 详情寻找明确错误。只有订单接口失败且下游客户端连接报错时，才根据这类连接线索尝试查 Payment up。该查询只是核对可用性，不能凭一个 POST 名称认定目标服务或根因。

## 3.2 关联边界和预算

优先按 Trace ID 查日志，缺失时才使用格式有效的请求 ID。没有可用标识时，不用同窗其他订单替代。只有普通成功请求、只有无关的 SELECT 且没有明确异常日志时，不安排 Payment 补查。补查结果为空要保留证据缺口。

沿用两位专家都参与调查且预算未耗尽的条件。Payment 专项补查最多一次，继续共享 7 次工具、3 轮模型采证的总预算。

## 3.3 如何判断优化有效？

与第 04 题的同一案例、方法、轮次对照。c02 应保留 Payment up 的有效采样。c03 应取得与展开链路对应的 Payment 池等待日志。分别记录是否触发、是否取到能区分故障的证据、是否查询为空或关联错误，最后再看报告有没有正确引用。

另用已有证据隐藏 Order 日志，检查仅凭 Trace 能否选对补查。这样的回放只能验证决策，不能证明当时未执行的查询一定有结果。
