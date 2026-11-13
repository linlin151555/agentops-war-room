# 支付不可用：服务停止或连接失败

## 1. 复现

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
$startTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.lab stop-payment
& ./venv/Scripts/python.exe -m app.scripts.load --count 2 --concurrency 1
docker compose ps -a
```

Payment 应为已停止；Order 仍在运行。新下单通常得到 503 PAYMENT_UNAVAILABLE，网络等待方式不同时也可能是 504。错误正文中的订单通常已保存成 PAYMENT_UNKNOWN。

先记录报告中的 request_id、trace_id、order_id、payment_id。停止的服务无法接受这次新请求，所以可能查不到对应支付记录；不能仅根据“查不到”推断所有历史不确定支付都没发生。

## 2. 观察区别于延迟的证据

等待几次采集后，在 Prometheus 查：

```promql
up{job="agentops",service_name="payment"}
```

本实验应变成 0。真实环境里 up=0 只说明抓取失败，还要排除监控网络或 /metrics 问题；这里结合 Compose 明确停止的状态，才能确认服务不在运行。

```powershell
Invoke-RestMethod http://127.0.0.1:8001/health
Invoke-RestMethod http://127.0.0.1:8001/ready
docker compose logs --tail 100 order payment
```

Order 的 health 和 ready 通常仍成功，因为 ready 检查自己的数据库，不要求 Payment 在线。Order 日志可能出现连接失败或无法解析服务名，具体底层错误随网络状态变化，不要硬记一种文本。

选择该失败请求的 trace_id 查询 Tempo。通常有 Order SERVER 与外发 CLIENT，没有本次调用的 Payment SERVER。这与“请求已进入 Payment 但执行很久”不同。

```powershell
$loadFile = Get-ChildItem artifacts/load -Filter *.json | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$report = Get-Content -LiteralPath $loadFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
$failed = $report.requests | Where-Object { $_.status_code -ge 500 } | Select-Object -First 1
$endTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.query_evidence logs --service order --request-id $failed.request_id --start $startTime --end $endTime
& ./venv/Scripts/python.exe -m app.scripts.query_evidence trace --trace-id $failed.trace_id
```

刚发送完异步 Trace 可能尚未可查，等几秒重试。若监控自身不可用，就不能把没有 Span 当作业务未执行的充分证明。

## 3. 恢复

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.load --count 6 --concurrency 2
docker compose ps -a
```

应看到 Payment 运行且就绪、新订单全部 201/PAID、Prometheus Payment up 恢复 1。等待滚动窗口后再确认 5xx 速率归零。

若 recover 仍失败，查 `docker compose logs payment`，先解决启动、数据库认证或迁移问题。已有容器被 down 删除后，要先 `docker compose up -d` 创建，start 不负责创建不存在的容器。
