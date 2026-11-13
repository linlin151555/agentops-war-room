# 连接池等待超时：进程活着，但连接借不出来

## 先用“借工具”理解连接池

数据库连接像能重复借用的工具。当前 Payment 业务池只有 1 个常规连接、不允许临时增加连接，其他请求最多等 0.25 秒。一个请求把连接借走 1 秒，其余并发请求可能等超时。

这次实验使用有限时间占用，finally 会归还连接。它不是永久连接泄漏，也不能用它证明系统具备处理所有数据库故障的能力。

## 1. 复现

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
$startTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.query_evidence metrics --service payment --metric pool_timeouts
& ./venv/Scripts/python.exe -m app.scripts.lab pool --seconds 1
& ./venv/Scripts/python.exe -m app.scripts.load --count 8 --concurrency 8 --interval 0
```

常见结果为 1 个 201、7 个 503，但具体数量受调度和其他请求影响，不作为每台机器必须相同的数字。重点是确实出现 PAYMENT_DB_POOL_TIMEOUT，Payment 侧是 DB_POOL_TIMEOUT，且累计池等待超时次数增加。

## 2. 查证据

Prometheus 分别执行：

```promql
db_pool_wait_timeouts_total{service_name="payment"}
```

```promql
db_pool_checked_out{service_name="payment"}
```

第一条看故障前后的差值，不要求原来一定为零。第二条看当前借出数，短实验可能在你点查询时已归还，所以要选故障窗口看图，不能因为此刻是零就否认过去排队过。

```powershell
$endTime = [DateTimeOffset]::UtcNow.ToString('o')
& ./venv/Scripts/python.exe -m app.scripts.query_evidence logs --service payment --event db_pool_wait_timeout --start $startTime --end $endTime
```

事件会包含 pool_size、max_overflow、pool_timeout_seconds、订单/支付编号。选一个失败请求的 Trace，应看到 Payment 下的 db.pool_hold 等待约 0.25 秒后异常退出，而不只是某个 SQL 本身执行了很久。

Payment 的 up 可能仍为 1，/metrics 不需要借业务数据库连接。/ready 使用业务池，在占用时可能短时失败。进程存在、能暴露指标，不代表能及时完成支付。

## 3. 为什么恢复开关仍可能可用

实验配置读写用独立控制连接池，避免业务池满时连关闭故障的操作也一直排队。控制池也不是不会出错；若数据库整体不可用，恢复接口仍可能失败。控制库失败不会被误计为业务池超时。

## 4. 恢复并验证释放

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.lab status
# 等已有占用自然释放后，再发新请求。
& ./venv/Scripts/python.exe -m app.scripts.load --count 6 --concurrency 2
```

status 中 db_hold_seconds 应为 0。随后新请求应全部 201/PAID；业务池空闲时 checked_out 回到 0；池超时累计次数不再随正常请求增加。累计次数保持 7 等历史值是正常的，不必重启服务来把图“清零”。

不要只靠增大池容量来掩盖实验。先确认故障开关已关闭和连接确实释放，再考虑真实业务是否需要调整容量、处理时间与并发。
