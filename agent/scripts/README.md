# Agent 联调脚本

从项目根目录运行。下表命令都可以加 `--help` 查看参数，它们直接使用本地监控栈，War Room API 可以保持关闭。

| 脚本 | 测试什么 | 需要 GLM |
| --- | --- | --- |
| [smoke_tools.py](smoke_tools.py) | 通过 direct 工具查询指标、日志和 Trace 搜索，有候选时再读详情，并校验证据索引、归属和原始文件哈希。 | 否 |
| [smoke_mcp.py](smoke_mcp.py) | 启动并复用一个 stdio MCP 子进程，核对四个工具、确认非法指标被拒绝，完成查询并核对真实归档。 | 否 |
| [diagnose.py](diagnose.py) | 从 CLI 用配置的真实模型循环选工具、获取证据和生成报告。支持 `--transport mcp` 或 `--transport direct`，默认 `mcp`。 | 是 |
| [fault_acceptance.py](fault_acceptance.py) | 自动准备基线、执行阶段 F 故障、恢复并生成 MCP 调查及验收记录。 | 是 |

## 1. 准备同一段查询窗口

如果栈已经启动并且手头有一段含业务流量的时间窗，直接设置 `$startUtc` 和 `$endUtc` 即可。也可以按下面步骤生成一小批实验订单。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
docker compose up -d
docker compose ps

$startUtc = [DateTimeOffset]::UtcNow.AddMinutes(-1).ToString('o')
& .\venv\Scripts\python.exe -m app.scripts.load --count 6 --concurrency 2
Start-Sleep -Seconds 10
$endUtc = [DateTimeOffset]::UtcNow.ToString('o')
```

`smoke_tools`、`smoke_mcp` 和 `diagnose` 都支持 `--service order` 或 `--service payment`。同时省略 `--start` 和 `--end` 时使用最近五分钟。显式传入时，两者都要带时区，查询窗口最多一小时。对比 direct 和 MCP 时，给两边传同一组时间。

## 2. 先跑不调用模型的工具联调

```powershell
& .\venv\Scripts\python.exe -m agent.scripts.smoke_tools --service order --start $startUtc --end $endUtc --require-trace
& .\venv\Scripts\python.exe -m agent.scripts.smoke_mcp --service order --start $startUtc --end $endUtc --require-trace
```

每次会打印新的调查目录和证据编号，结果在 `artifacts/investigations/<inv_...>/evidence.json` 和 `raw/` 下。`observed` 表示有可用观测，`empty` 表示查询成功但未发现可用观测。`--require-trace` 要求实际查到详情，窗口没有候选 Trace 时退出码为 `1`。去掉这个参数后，无候选的窗口也能用于检查指标、日志、搜索及归档。

## 3. 再跑真实 Agent 调查

先确认项目的 `.env.agent` 或进程环境已配置模型。这个命令会向配置的模型端点发送调查描述和工具证据投影。

```powershell
& .\venv\Scripts\python.exe -m agent.scripts.diagnose --transport mcp --service order --start $startUtc --end $endUtc --symptom '请搜索 Order 的调用链，选择一条查看详情，并在报告中引用证据。'
```

终端会打印调查目录、模型轮数、工具次数和报告状态。同一目录有 `report.json`、`report.md`，有工具尝试时也会有 `events.jsonl`。用事件的 `transport` 确认实际调用路径，用报告的 `evidence_links` 对照索引。报告降级、证据为空或存在工具错误时，命令会留存现有结果并返回非零退出码。

CLI 联调直接运行调查图。HTTP 创建事件、轮询和报告下载见 [API 自动化测试](../tests/README.md)。阶段 F 的真实场景命令见第 4 节。

## 4. 阶段 F 故障验收

正常流量联调通过后，保持 Docker Compose 运行，并确认 GLM 已配置。在项目根目录执行下面任意一条。

```powershell
# 依次运行三个场景
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance all

# 也可以只运行某个场景
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance delay
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance stop-payment
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance pool
```

| 场景参数 | 脚本执行内容 | 检查的 Order 错误 |
| --- | --- | --- |
| `delay` | Payment 延迟 4 秒，发 6 个订单，并发 2。 | `PAYMENT_TIMEOUT` |
| `stop-payment` | 停止本项目的 Payment，发 4 个订单，并发 1。 | `PAYMENT_UNAVAILABLE` |
| `pool` | 连接持有 1 秒，同时发 8 个订单。 | `PAYMENT_DB_POOL_TIMEOUT` |

每轮自动检查基线订单，注入故障、发负载并固定 UTC 时间窗。故障步骤报错时也会尝试恢复 Payment。恢复订单通过后，脚本对刚才的故障窗口调用真实 GLM 和 MCP。

终端会打印调查目录和验收记录路径。报告在 `artifacts/investigations/<inv_...>/report.json` 和 `report.md`，验收记录在 `artifacts/evaluation/week04/<inv_...>.json`，包含实际故障、每段负载结果和报告摘要。人工核对报告后填写 `manual_judgment`。未观察到预期的 Order 错误、调查失败或恢复失败会返回非零退出码。

证据后端故障对照可用 `python -m unittest -v agent.tests.test_mcp` 中的模拟 HTTP 503 用例检查。各场景的人工判定依据参见 [第 4 周指南](../../docs/agent/第4周_单Agent诊断MVP_动手实现指南.md#13-三个真实场景怎么验收)。
