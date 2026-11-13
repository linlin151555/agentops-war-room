# 故障排查手册

Runbook 就是可照着执行的排障步骤。它不是功能开发计划，也不是测试报告；它回答的是：某种异常发生后，先观察哪些证据，怎样缩小范围，如何恢复并确认。

这里的三份手册同时可以用来做本地故障练习。全部命令从项目根目录执行，先启动 Docker Compose 环境，每次只实验一种故障。

| 你看到的现象 | 建议先读 | 关键区别 |
| --- | --- | --- |
| 下单等约 3 秒后 504，但支付服务还在线 | [支付延迟](payment-delay.md) | Payment 可能稍后成功 |
| 下单 503/504，Payment 的采集 up=0 | [支付不可用](payment-unavailable.md) | 请求没有进入停止的服务 |
| 并发请求部分成功、部分 503，池超时计数增加 | [连接池等待超时](payment-pool-wait.md) | 服务活着，但数据库连接不够及时借出 |

这只是定位入口，不是靠一个状态码直接断言根因。比如 503 既可能来自连接问题，也可能来自连接池等待，要结合错误正文、日志、指标和 Trace。

## 所有手册共用的起点

```powershell
docker compose ps -a
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.lab status
```

recover 使用已有容器；如果之前执行过 down，先 `docker compose up -d`。status 应显示延迟 0、连接占用 0、拒绝支付 false。

故障期间保留请求/订单/支付/Trace 编号和起止时间。恢复优先清除故障配置或启动服务，不需要 reset 清库。恢复后历史 UNKNOWN 不会自动对账成 PAID。

原始阶段实测保留在 [历史验收目录](../../weekly_result/)，当前手册使用现在的命令和代码能力。未来 Agent 可学习排查思路，但不应预先得到“本次实际注入的是哪种故障”的答案。
