# 支付延迟：Order 超时，Payment 可能稍后完成

## 先理解这次实验

Order 默认最多等 Payment 3 秒。把 Payment 的模拟处理改成 4 秒，Order 会先返回 504，但 Payment 已保存的处理仍可能继续到 SUCCEEDED。这能帮助你理解“没有等到结果”与“明确失败”的区别。

## 1. 复现并保存编号

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
$startTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.lab delay --seconds 4
& ./venv/Scripts/python.exe -m app.scripts.load --count 2 --concurrency 1
```

预期出现 504，正文代码 PAYMENT_TIMEOUT，并包含 order_id、payment_id、order_status=PAYMENT_UNKNOWN。如果你修改过 Order 超时设置，4 秒不一定足以触发，应先核对配置。

脚本会打印本次报告路径。下面从最新报告读出一个失败请求；实验期间不要同时运行其他压测：

```powershell
$loadFile = Get-ChildItem artifacts/load -Filter *.json | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$report = Get-Content -LiteralPath $loadFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
$failed = $report.requests | Where-Object { $_.status_code -eq 504 } | Select-Object -First 1
$failed | ConvertTo-Json -Depth 8
Invoke-RestMethod ("http://127.0.0.1:8001/orders/" + $failed.body.error.order_id)
Invoke-RestMethod ("http://127.0.0.1:8002/payments/" + $failed.body.error.payment_id)
```

Payment 可能暂时仍是 PENDING，等一两秒再查。应能观察到它最终 SUCCEEDED，而原订单仍 UNKNOWN，因为当前没有自动对账任务。

## 2. 查证据，确认是哪一段慢

Prometheus 执行：

```promql
up{job="agentops"}
```

两个目标通常仍为 1，说明这不是把 Payment 直接停止。再看 Order 的 5xx 速率与 p95，在故障窗口内应能观察到错误和延迟升高。

```powershell
$endTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.query_evidence logs --service order --request-id $failed.request_id --start $startTime --end $endTime
& ./venv/Scripts/python.exe -m app.scripts.query_evidence logs --service payment --request-id $failed.request_id --start $startTime --end $endTime
& ./venv/Scripts/python.exe -m app.scripts.query_evidence trace --trace-id $failed.trace_id
```

Order 日志应有 payment_timeout，Payment 中可能稍后才出现 payment_completed。若查询时它还未完成，稍后更新 endTime 再查。Trace 中通常能看到 Order 等待约 3 秒，Payment 工作约 4 秒。

HTTP 客户端 Span 被外层取消时状态可能未标 ERROR，不要只看一个颜色。Order 的 504、日志、支付终态与时间线一起才说明“调用方先放弃等待，服务端稍后完成”。

## 3. 恢复并确认

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.lab status
& ./venv/Scripts/python.exe -m app.scripts.load --count 6 --concurrency 2
```

应全部 201，正文 PAID。清开关影响后续请求，已读到 4 秒配置的在途请求不一定立刻停止等待。再等约 30 秒，看 Order 的滚动 5xx 速率回到零。

不要通过盲目重复下单或清空数据库“恢复”。查明原支付结果比创建另一笔支付更重要。
