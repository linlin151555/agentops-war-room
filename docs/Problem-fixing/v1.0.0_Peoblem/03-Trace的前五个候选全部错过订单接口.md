# 第一阶段 · 第 03/13 题【工具异常 · Tempo 候选排序】：Trace 的前五个候选全部错过订单接口

# 一、理解问题

## 1.1 有订单 Trace，为什么专家只查了 SELECT？

打开 [v1.0.0 逐轮终评](../agent/v1.0.0版本评测结果.md#7-逐轮终评)，找到 c03 Multi 第 2 轮，调查编号为 [inv_f156310ec8bc464196e1b891af7cba64](../../artifacts/investigations/inv_f156310ec8bc464196e1b891af7cba64/report.md)。

Trace 可以理解为一次请求的调用记录。`POST /orders` 通常从订单接口开始，可以继续核对它调用 Payment 的过程。`SELECT` 表示一次数据库查询。在这一轮，专家展开的 SELECT 没有提供订单与支付之间的调用关系。

顺着[原始 Tempo 响应](../../artifacts/investigations/inv_f156310ec8bc464196e1b891af7cba64/raw/ev_22fc79ae3b937fe4d7fe7825.json)和[模型收到的证据](../../artifacts/investigations/inv_f156310ec8bc464196e1b891af7cba64/evidence.json)往回看，信息是在这一步丢失的。

```text
Tempo 返回 20 条候选
  ├─ 第 1～10 条   SELECT
  ├─ 第 11～16 条  POST /orders
  └─ 其余 4 条
       ↓ 工具按原顺序取前 5 条
专家只能从 5 条 SELECT 中选择
       ↓ get_trace
取得一条数据库查询的详情
```

只要候选列表里没有订单接口，模型就无法从这份列表选出订单 Trace。第 02 题优化了日志明细，本题使用相同的思路，在固定展示数量下先选取更有用的候选。

## 1.2 直接选最慢的一条会怎样？

这一轮 6 条订单 Trace 的情况如下。最后一列是评测时用[负载记录](../../artifacts/load/2db65dd0.json)按完整 Trace ID 核对的结果，排序函数看不到这一列。

| 原始位置 | Trace ID 末六位 | 总耗时 | Tempo 错误信号 | 实际 HTTP 结果 |
|---|---|---:|---|---|
| 11 | 117517 | 317 ms | 有 | 503 |
| 12 | 3f969b | 311 ms | 有 | 503 |
| 13 | 87b763 | 321 ms | 有 | 503 |
| 14 | fc162e | 319 ms | 有 | 503 |
| 15 | 8813a2 | 320 ms | 有 | 503 |
| 16 | 89fffc | 1,056 ms | 缺少错误计数 | 201 |

最慢的一笔恰好成功了。这个场景中，取得连接的请求会持有连接一段时间，其余请求等待超时后反而更早结束。单纯按耗时倒序会把成功请求排在最前面。

所以要分开检查三个问题。前五条有没有订单接口？其中有没有实际返回 503 的请求？最后模型有没有展开一条失败请求？前两项可以用固定响应验证，第三项需要真实调查轨迹。

# 二、分析当前代码

## 2.1 Tempo 搜索和工具展示有两层限制

[EvidenceClient.search_traces()](../../app/observability/queries.py#L102) 通过服务名和调查时间窗查询 Tempo，查询上限为 20。查询 Order 服务时，满足服务条件的数据库操作和订单入口都可能进入结果。

[agent/mcp_server.py](../../agent/mcp_server.py) 中的 `search_traces()` 对每条候选做如下处理。

```python
item = pick(row, ("rootServiceName", "rootTraceName", "durationMs"))
traces.append({"trace_id": trace_id, **item})
```

这里丢掉了原始响应中 `serviceStats` 的错误信息。随后执行：

```python
"traces": traces[:MAX_TRACE_CANDIDATES]
```

[projection.py](../../agent/investigation/projection.py#L9) 将 `MAX_TRACE_CANDIDATES` 设为 5。旧代码直接采用 Tempo 的返回顺序，前面 10 条都是 SELECT 时，后面的订单候选没有展示机会。[graph.py](../../agent/investigation/graph.py) 的本地工具路径也直接取前五条，需要同步修改。

## 2.2 为什么模型不能直接展开第 11 条？

[日志与链路专家](../../agent/investigation/experts.py#L150) 先尝试从已取得的日志中提取 Trace ID，没有可用 ID 时才搜索 Tempo。之后专家从展示的候选列表中选择一个 ID 调用 `get_trace`。

MCP 只允许读取本次调查已展示过的 Trace。这个限制防止模型根据猜测访问无关调用链。修复时保留这条限制，只把排序放在截取前面。第 04 题将另外处理首次日志查询过窄的问题。

# 三、设计修改方案

## 3.1 先排序，再取前五条

当原始响应中存在合法的 Trace ID 时，按以下顺序比较，每一级相同才比较下一级。

| 优先级 | 比较内容 | 作用 |
|---|---|---|
| 1 | 是否匹配本次调查已展示的失败日志 Trace ID | 优先核对已经发现的失败请求 |
| 2 | 根操作是否为目标接口 | Order 优先 `POST /orders`，Payment 优先 `POST /payments` |
| 3 | `serviceStats` 中是否有服务明确记录 `errorCount > 0` | 优先检查出现错误 Span 的链路 |
| 4 | 已知耗时从长到短 | 其他条件相同时先查较慢的候选 |
| 5 | 保留原有顺序 | 条件完全相同时，重复回放得到相同顺序 |

同一条 Trace 上可能有多个错误 Span，不能把错误数相加当作失败请求数。错误计数缺失时标记为未知。耗时缺失时保留空值，只在排序时把它放在同级已知耗时之后。没有合法 Trace ID 的记录无法展开，单独用返回数与有效数的差值反映。

c03 第 2 轮首次日志为空，没有可关联的失败 ID。此时第 2～4 条规则就能发挥作用。前五条订单 Trace 的耗时依次为 321、320、319、317、311 ms。1,056 ms 的成功请求仍在原始响应里。

## 3.2 保留统计，明确排序能力的边界

新摘要保留 `returned_count`（原始返回数）、`candidate_count`（有效候选数）、`shown_count`（筛选后送入证据投影的条数）和 `possibly_truncated`。最终展示还受 12 KB 证据大小限制，检查模型实际看到的数量时以 `len(observations["traces"])` 为准。

本次仍按原服务、时间窗和上限 20 搜索，不加操作名或耗时过滤，不放宽 Trace 读取权限。c02 第 1 轮有 4 笔 503，但 Tempo 的 20 条里只有 2 笔。排序最多找回这 2 笔。想找其余请求，需要另测缩小查询范围或通过失败日志获得可用的 Trace ID。

## 3.3 如何验收

用 v1.0.0 的 8 轮原始响应，先运行真实 MCP 工具，再读取负载记录中的 503 Trace ID 进行评分。完整负载标签只用于评分，不进入候选选择。

| 案例 | Multi 轮次 | 每轮原始订单候选 | 原版前五条订单数 | 候选方案前五条订单数 | 其中经核实的 503 数 |
|---|---|---|---|---|---|
| c02 停服 | 1、2、3 | 2、2、2 | 0、0、0 | 2、2、2 | 2、2、2 |
| c03 连接池等待 | 1、2、3 | 8、6、6 | 0、0、0 | 5、5、5 | 5、5、5 |
| c05 停服 | 1 | 3 | 0 | 3 | 3 |
| c06 连接池等待 | 1 | 6 | 0 | 5 | 5 |

[原版回放](../../artifacts/repair/03/before.txt)与[候选方案回放](../../artifacts/repair/03/candidate.txt)显示，前五条有订单接口的轮数从 0/8 提升到 8/8，前五条有已核实失败请求的轮数也从 0/8 提升到 8/8。这些轮次来自 4 个实验窗口，部分轮次的原始响应完全相同。它们不能证明真实模型已经正确诊断了 8 次。

真实模型选测 c02 Multi 第 1 轮与 c03 Multi 第 2 轮，分别检查停服和连接池等待。核对 `search_traces` 的展示结果、`get_trace` 的实际选择、报告关键证据及调用成本。如果本轮从日志直接取得 ID，未调用搜索工具，单独标注本题排序未触发。

# 四、补充优化：Trace 详情保留错误信息

**问题归因：工具异常 · get_trace 在整理 Span 时丢失错误原因**

## 4.1 找到失败请求后，模型为什么还要猜原因？

第 03 题的三次真实调查都展开了返回 503 的订单链路。候选里的 `has_error` 能提示整条链路存在错误，定位原因还要看具体哪个 Span 失败了。

以 [c03 加跑的原始 Trace](../../artifacts/investigations/inv_6ad8f50f02014ff2b7d7142a623ebbfe/raw/ev_706d867b2cea7e087bf06c81.json) 为例。原先模型能看到 Payment 的 `db.pool_hold` 耗时约 250.78 ms，原始 Span 还明确记录了连接池等待超时、池大小和等待上限。旧代码只复制 `SPAN_FIELDS` 中的基础字段，丢掉了 `status` 和 HTTP 状态码。仅凭耗时很难分清获取连接超时与成功获取后持有连接。

## 4.2 具体修改

[projection.py](../../agent/investigation/projection.py) 新增 `project_span()` 和 `trace_details()`。[MCP 的 get_trace](../../agent/mcp_server.py) 与[本地工具路径](../../agent/investigation/graph.py) 共用这两段逻辑。

| 新字段 | 示例 | 含义 |
|---|---|---|
| `status_code` | `STATUS_CODE_ERROR` | 当前 Span 明确报告错误。未设置时不推断成功 |
| `http_status_code` | `503` | 当前 HTTP 操作的响应码，兼容新旧两种属性名 |
| `error_type` | `ConnectError`、`TimeoutError` | 从错误消息识别出的已知异常类型 |
| `error_summary` | 主机名无法解析 | 从已知消息模式生成的简短说明 |

错误消息可能包含地址、凭据或 SQL。工具只检查消息的前 512 个字符，通过固定模板生成主机名解析失败和连接池等待超时两类摘要。未识别的消息不原样传给模型。原始响应仍保存在调查目录中。

超过 20 条 Span 或单条证据超过 12 KB 时，优先保留含具体原因、异常类型或错误状态的记录，再恢复入选记录的原始顺序。查询时间窗、候选排序、Trace 访问权限和调查预算均未改变。

## 4.3 两份真实归档的回放结果

| 案例 | 修改前模型可见 | 修改后新增信息 |
|---|---|---|
| [c02 Multi 第 1 轮](../../artifacts/investigations/inv_af89c097b6514077813d1d6e58a4dc3d/raw/ev_97f0c56b07dc51abebb03ecb.json) | 出站 POST 耗时约 1,286 ms | 出站 POST 报 `ConnectError`，主机名无法解析。订单入口返回 503 |
| [c03 Multi 第 2 轮加跑](../../artifacts/investigations/inv_6ad8f50f02014ff2b7d7142a623ebbfe/raw/ev_706d867b2cea7e087bf06c81.json) | `db.pool_hold` 耗时约 250.78 ms | `TimeoutError`，连接池等待超时，池大小 1，额外连接上限 0，等待上限 0.25 秒。订单与支付接口均返回 503 |

两份原始响应的哈希均与归档一致。通过 MCP 先搜索再展开原调查选中的 Trace，并核对本地路径，新增字段一致。详见[回放前后对照](../../artifacts/repair/03/trace-details.json)。主机名无法解析只能说明本次连接失败，确认 Payment 是否停服仍需结合指标和业务日志。

可用以下命令复测错误摘要、敏感文本过滤、尾部错误保留和证据大小限制。

```powershell
.\venv\Scripts\python.exe -X utf8 -m unittest agent.tests.test_trace_details
```

本次验证了工具交给模型的内容，未重新调用大模型，不更新原有端到端评分。
