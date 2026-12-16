# 七分钟演示 · 订单超时后，支付到底成功了吗？

本页附有可共享的脱敏摘录。只用仓库文件也能讲完整个案例。真实订单请求和链路用 A、T 代称，Span 的开始时间以 Order 入口为零点，保留毫秒近似值。摘录不用于验证原始文件哈希。

## 演示前

打开[首页架构图](../../README.md#三条运行路径)、本页、[评分结果](results.md)和[恢复验收](recovery.md)。如需现场交互，按首页准备控制台及本地知识索引。预先发一笔正常订单，保存响应。历史故障用本页或本机档案讲解，明确标注为历史记录。不要为了演示重复提交恢复。隐藏终端中的凭据、原始请求、用户路径和未脱敏日志。

| 时间 | 展示操作 | 可以这样讲 |
|---|---|---|
| 0:00–0:45 | 正常订单和架构图 | 两本书合计 11800 分，正常返回 201 和 PAID。如果前端收到 504，我们还能断定付款失败吗？ |
| 0:45–2:00 | 切到 c01 第一轮的历史 Multi 轨迹 | 指标专家和日志链路专家并行。看到 payment_timeout 后补查 Payment 的 up。抓取得到响应只能说明当时能访问监控端点。 |
| 2:00–3:15 | 展示下面的 A 请求，依次读 3000、4013 和 SUCCEEDED | Order 已经放弃等待，Payment 还在执行。必须用支付业务状态确认结果。 |
| 3:15–4:00 | 控制台「运维知识库」检索“支付超时后怎么核对支付结果？” | 手册指导查什么，当前订单的事实要从本次请求取证。已有增强回答时点引用，离线可看下方原文链接。 |
| 4:00–5:45 | 展示两轮历史恢复记录和审批前后状态 | 先独立验证，重启后找回原任务。批准只写一次，拒绝保持零写入。更改配置后还要验证订单。 |
| 5:45–7:00 | 展示 cf03 反例和三方法比较 | 两条时间接近的日志可能来自不同请求。给出正确故障类别和整份报告有依据是两个指标。 |

## 证据卡一 · c01 的同一笔订单

第 8 周真实延迟实验，第一轮。下表综合同窗 Single 的链路与 Rule 取得的两端日志。最后一项业务终态从同窗历史 Payment 日志另行核对，不能用来为没有引用它的模型报告加分。

| 来源 | 同请求 A、同链路 T 的观测 | 能判断什么 |
|---|---|---|
| Order 日志 | payment_timeout，PAYMENT_UNKNOWN，HTTP 504，请求耗时 3012.63 ms | 等待超时，订单侧尚不知道支付终态 |
| Trace | Order 的 POST 客户端耗时 3000.23 ms，Payment 的 POST /payments 服务端耗时 4012.72 ms | 支付处理超过客户端等待上限 |
| Payment 请求日志 | request_completed，201，4012.41 ms | 下游 HTTP 请求较晚结束 |
| Payment 业务日志 | payment_completed，payment_status=SUCCEEDED | 这一笔支付实际成功。其他请求仍要分别核实 |

Multi 同轮实际轨迹为 initial:metrics 与 initial:logs_traces 两路采证，随后执行 followup:payment_up。最终报告识别了延迟，但把 Payment 的 INSERT 和 UPDATE 都放在末尾。原始 Span 显示 INSERT 在约第 14 ms，UPDATE 约在第 4019 ms。对主因有把握，仍要核实报告中的细节。

知识库示例可直接打开[支付超时手册](../../knowledge/runbooks/order-payment-timeout.md)。保留题的实际回答摘录为“PAYMENT_UNAVAILABLE：应先检查 Payment 的网络连接、服务健康情况和请求异常。”引用块为 `order-payment-timeout:1.0:02:01`。若本地模型不可用，展示这次历史回答和手册原文。

## 证据卡二 · 独立的两轮恢复

恢复使用另两次 5 秒延迟实验，与上面的 4 秒诊断案例分开。两轮各有 6 笔健康订单和 6 笔 504，验证栈均通过。API 重启后仍为 waiting_approval，方案摘要未变，尚无执行记录。

| 人工决定 | 任务终态 | 重复提交后恢复写入 | 实际结果 |
|---|---|---:|---|
| 批准 | completed | 1 | 延迟 5 → 0 秒，6/6 PAID，5xx 为 0，最大 31.5 ms |
| 拒绝 | rejected | 0 | 执行记录为空，延迟仍为 5 秒。保留现场后另行授权清理 |

## 证据卡三 · cf03 的错误关联

固定回放刻意换掉下游请求编号。Order 在 08:00:04 UTC 记录请求 r1 超时并返回 504，Payment 在 08:00:05.020 记录请求 r2 用时 4020 ms、HTTP 200。没有共享 Trace。Single 看到了两个编号，仍把 r2 的耗时归为 r1 超时的原因。合理答复应保留证据不足，并请求 r1 的 Payment 记录或可关联的链路。

**收尾**　12 次真实故障调查中，Rule、Single、Multi 的主因类别分别匹配 12、8、3 次，整份报告严格通过 12、1、0 次。三种方法在正常窗口都没能确认健康。样本来自六个故障配置，开发窗口有重复，结论限于这批实验。

## 本机排练索引

下列编号只用于寻找历史文件。新环境没有这些归档时，使用上面的脱敏卡片。CLI 调查从归档打开，控制台显示的是 API 创建的事件。

| 内容 | 本地编号或入口 |
|---|---|
| c01 第一轮 Multi | `inv_0371c284b7fa4dbb8800909dc20a4ba3` 的 events.jsonl |
| c01 第一轮 Single | `inv_6c3f2fa94a424fb28b856644517e4cb1` 的 report.json 和 evidence.json |
| c01 第二轮 Single 的支付业务日志 | 在逐轮索引找 c01、single、2，按 payment_completed 核对同请求 |
| 恢复批准与拒绝 | `rem_dd51469729b644359da50f895dbe465f` 和 `rem_598e114545bf4258808fdf343f1e0804` |
| cf03 Single | `inv_8533c55fd3894281bc61a0d7a2cd8078` |

在原实验机可用 [逐轮索引](../../artifacts/evaluation/w820261216205143/rounds.md) 或以下只读命令核对 Multi 轨迹。演示前切回脱敏内容。

```powershell
$id = 'inv_0371c284b7fa4dbb8800909dc20a4ba3'
Get-Content "artifacts/investigations/$id/events.jsonl" -Encoding UTF8 |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object { $_.event -in 'route','tool_result','aggregate','investigation_finished' } |
    Format-Table event,task_id,expert,tool_name,status
```
