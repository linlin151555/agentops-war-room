# 受控恢复验收

2026-12-16，批次 `w820261216205143`。主栈为 agentops-week02-lab，验证栈为 agentops-week06-verify。两轮均由操作者在核对待审批方案后作出决定。每轮使用 Single Agent 经 MCP 调查，调用 GLM 4 次，尝试工具 8 次。恢复验收独立于 69 条诊断对照。

| 检查项 | 批准轮 | 拒绝轮 |
|---|---|---|
| 基线支付成功数，最大耗时 | 6/6，80.84 ms | 6/6，27.8 ms |
| 注入 5 秒延迟 | 6/6 返回 504 PAYMENT_TIMEOUT | 6/6 返回 504 PAYMENT_TIMEOUT |
| 关联请求的 Payment 完成耗时 | 5012.84 ms | 5013.2 ms |
| 独立验证 | 通过 | 通过 |
| 重启 API 后按原任务查询 | waiting_approval，无执行记录 | waiting_approval，无执行记录 |
| 方案、验证编号与摘要 | 与重启前一致 | 与重启前一致 |
| 重复提交相同决定 | 审批记录一致 | 审批记录一致 |
| 最终状态 | completed | rejected，无执行记录 |
| 验收期间主栈恢复写入 | 1 次 | 0 次 |
| 验收时延迟 | 0 秒 | 5 秒 |
| 主栈恢复复核 | 6/6 PAID，无 5xx，最大 31.5 ms，低于 2000 ms | 未执行恢复 |

两条路径均通过。拒绝轮两次 query_metrics 返回 RuntimeError，关联的 Order 超时日志和 Payment 完成日志仍支持方案。指标查询失败原因尚未确定。每种决定只验收一轮，无法由此推断长期成功率。

拒绝记录落盘后，经操作者授权，单独按预期值 5 秒清理本次延迟。回读确认延迟及连接占用均为 0，拒付为 false，无未结束任务。清理发生在拒绝验收窗口之后，单独记录。关闭临时 API 和验证栈，主栈保持运行。

## 本地证据

原始记录保存在本地 artifacts 目录，不随文档发布。

| 决定 | 任务和审批 | 重启与清理 |
|---|---|---|
| 批准 | [原方案](../../artifacts/evaluation/week06/rem_dd51469729b644359da50f895dbe465f.json) · [批准结果](../../artifacts/evaluation/week06/rem_dd51469729b644359da50f895dbe465f_approve_5063cbae.json) | [重启核对](../../artifacts/evaluation/w820261216205143/rem_dd51469729b644359da50f895dbe465f-restart.json) |
| 拒绝 | [原方案](../../artifacts/evaluation/week06/rem_598e114545bf4258808fdf343f1e0804.json) · [拒绝结果](../../artifacts/evaluation/week06/rem_598e114545bf4258808fdf343f1e0804_reject_6e1f1b9a.json) | [重启核对](../../artifacts/evaluation/w820261216205143/rem_598e114545bf4258808fdf343f1e0804-restart.json) · [单独清理](../../artifacts/evaluation/w820261216205143/rem_598e114545bf4258808fdf343f1e0804-cleanup.json) |
