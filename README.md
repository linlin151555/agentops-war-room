# AgentOps War Room

一笔订单返回 504 时，钱到底扣了没有？这个本地实验项目让你从订单日志找到同一笔支付的调用链，检查 Agent 给出的依据，再决定是否批准恢复。Python 版包含 Order、Payment、只读调查工具、知识库、人工审批和 React 控制台。

[7 分钟演示与脱敏样例](evaluation/week08/demo.md) · [评测流程](evaluation/evaluation_process.md) · [第 8 周结果](evaluation/week08/results.md) · [恢复验收](evaluation/week08/recovery.md) · [交付检查](evaluation/week08/delivery.md)

## 三条运行路径

```mermaid
flowchart LR
  subgraph T["交易与遥测"]
    O[Order] -->|支付请求| P[Payment]
    O --> DB[(PostgreSQL)]
    P --> DB
    O & P -->|指标| M[Prometheus]
    O & P -->|日志| A[Alloy] --> L[Loki]
    O & P -->|Span| C[OTel Collector] --> X[Tempo]
  end
  subgraph D["只读调查与知识"]
    UI[React 控制台] --> API[War Room API]
    API --> G[Single / Multi]
    G --> Q[只读 MCP 或直接查询]
    G --> F[(报告与证据归档)]
    API --> K[手册检索] --> B[Ollama 与本地索引]
    G --> GLM[外部聊天模型]
    K -->|增强回答| GLM
  end
  Q --> M & L & X
  subgraph R["受控恢复"]
    R1[方案和证据核对] --> V[独立验证栈]
    V -->|通过| H{人工审批}
    H -->|拒绝| N[零写入]
    H -->|批准| W[条件恢复] --> Z[订单复核]
  end
  API -->|启用恢复模式| R1
  W -->|只清除匹配的延迟| P
```

## 从空目录到第一笔订单

使用 Windows PowerShell。以下命令从仓库根目录运行。准备 Python 3.11.9、Node 24.20.0、Docker Desktop 和运行中的 Docker 引擎。知识功能另需 Ollama。没有聊天模型密钥时，仍可完成下单、只读工具联调、手册检索和离线回归。

**终端一**负责安装、交易栈、建库和 API。先检查本机是否已有 `agentops-week02-lab` 项目。Compose 使用固定项目名，另建目录也会复用同名卷。已有实验时先协调端口和数据，避免并行启动。端口为 5433、8001、8002、9090、3100、3200、4318、3000，另给 API 和前端保留 8010、5173。

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
docker compose ls -a
if (-not (Test-Path .\venv\Scripts\python.exe)) { py -3.11 -m venv venv }
$py = '.\venv\Scripts\python.exe'
& $py --version
& $py -m pip install -r requirements-agent.txt -c evaluation/week08/python-freeze.txt
& $py -m pip check
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
if (-not (Test-Path .env.agent)) { Copy-Item .env.agent.example .env.agent }
npm.cmd --prefix .\console ci
```

在新环境首次建库前，按 [.env.example](.env.example) 设置本地数据库和实验凭据。不要覆盖旧库配置。按 [.env.agent.example](.env.agent.example) 在本机填写 AGENT_API_KEY，核对端点、模型和额度。调查症状和证据投影、增强问答的问题及命中片段会发到所配模型端点，避免使用敏感数据。不要提交真实配置和 artifacts。

```powershell
docker compose config --quiet
if ($LASTEXITCODE) { throw '请检查 .env 和 Compose 配置' }
docker compose up -d --build
if ($LASTEXITCODE) { throw '请检查构建和迁移日志' }
docker compose ps -a
```

等 migrate 正常退出，Order、Payment、PostgreSQL 健康。Loki、Tempo 可能还需要几十秒。以下检查需全部通过，若返回 503，等服务就绪后只重试检查。

```powershell
foreach ($path in '8001/ready','8002/ready','9090/-/ready','3100/ready','3200/ready') {
    Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$path" -TimeoutSec 5 -ErrorAction Stop |
        Select-Object StatusCode
}
& $py -m app.scripts.lab status
```

确认 delay_seconds 和 db_hold_seconds 均为 0，decline_payments 为 false。提交一笔实验订单，预期 HTTP 201、PAID、11800 分。保存请求编号和返回的 X-Trace-ID。

```powershell
$startUtc = [DateTimeOffset]::UtcNow.AddMinutes(-1).ToString('o')
$requestId = 'demo-' + [guid]::NewGuid().ToString('N')
$order = Invoke-WebRequest -UseBasicParsing -Method Post -Uri http://127.0.0.1:8001/orders -ContentType 'application/json' -Headers @{'X-Request-ID'=$requestId} -Body '{"product_id":"book","quantity":2}'
$order.StatusCode
$order.Content
$requestId
$order.Headers['X-Trace-ID']
Start-Sleep -Seconds 10
$endUtc = [DateTimeOffset]::UtcNow.ToString('o')
& $py -m agent.scripts.smoke_mcp --service order --start $startUtc --end $endUtc --require-trace
```

只读联调不调用 GLM。检查指标、日志、Trace 搜索和详情。工具查到的首个候选可能是健康检查，按本次编号核对 [Grafana](http://127.0.0.1:3000) 中的日志和调用链。若未采到 Trace，查看[联调说明](agent/scripts/README.md)和[后端排障手册](docs/backend/runbooks/README.md)，不要直接断言请求未执行。

## 建库、启动 API 与控制台

使用默认 Ollama 地址 127.0.0.1:11434。若未运行，另开终端保持 `ollama serve`。仅当本机缺少模型时运行 `ollama pull bge-m3:latest`。若模型在自定义目录，可按[本机实验记录](evaluation/week08/README.md)设置 OLLAMA_MODELS 和 11439 端口，建库与 API 必须指向同一服务。

```powershell
ollama list
& $py -m agent.scripts.index_runbooks
```

预期 6 份手册、18 个知识块，生成 artifacts/knowledge/index.json。没有使用知识功能时可跳过建库。继续在终端一运行单 worker API 并保持运行。

```powershell
$env:WAR_ROOM_MODE = 'disabled'
$env:AGENT_WORKFLOW = 'single'
$env:AGENT_TOOL_TRANSPORT = 'mcp'
& $py -m uvicorn agent.api:app --host 127.0.0.1 --port 8010 --workers 1
```

**终端二**在仓库根目录运行并保持开启。

```powershell
npm.cmd --prefix .\console run dev
```

打开 [控制台](http://127.0.0.1:5173)，Vite 将 /api 转发到本机 8010。可检查 [API 健康状态](http://127.0.0.1:8010/health)。

1. 首次运行应看到空列表。选择「创建事件」，服务选 order，时间范围用本地时间覆盖刚才的订单，症状填写“请检查这个时间窗内的订单交易情况”。控件精确到分钟，结束时间应晚于该笔请求。若建库较久，手动调整范围。
2. 「启动调查」会消耗聊天额度。查看「执行轨迹」「调查报告」「证据列表」，刷新后按原事件找回记录。要运行 Multi，先停止 API，在同一终端将 AGENT_WORKFLOW 改为 multi 并重新运行 uvicorn，保留 mcp。
3. 「运维知识库」输入“订单超时后怎样确认支付结果？”。「检索手册」只用本地向量服务。「AI 增强回答」有命中时调用 GLM，可点击引用查看原文。
4. [7 分钟演示](evaluation/week08/demo.md)提供历史故障、恢复和失败复盘。批量评测 CLI 的调查不会自动成为控制台事件，使用逐轮索引查看归档。

## 恢复、清理和停止

默认关闭恢复。只有独占实验栈并确认允许写订单、调用 GLM 和注入故障后，才按[第 6 周恢复验收](agent/scripts/README.md#第-6-周恢复验收)启动独立验证栈并切换 API。普通诊断、问答和 CI 都不需要恢复令牌。

先核对任务、执行记录及实际配置。待审批、执行中或 needs_review 时先查现场。拒绝会保留故障。以下 recover 会启动 Payment 并重置三个开关，仅在确认无需保留任何故障、没有待执行任务且获得清理授权时运行。

```powershell
.\venv\Scripts\python.exe -m app.scripts.lab status
# 确认后才执行下一行
# .\venv\Scripts\python.exe -m app.scripts.lab recover
```

复查开关并确认业务正常。用 Ctrl+C 关闭本次启动的 API、前端和临时 Ollama。仅停止自己启动的项目，保留数据卷。

```powershell
# 仅在本次启动过独立验证栈时运行
# docker compose --env-file .\artifacts\recovery\verify.env -p agentops-week06-verify -f compose.verify.yaml stop
docker compose stop
```

## 复现边界

- 单机文件归档和 SQLite 恢复检查点依赖本地磁盘，API 只用一个 worker。实验接口和匿名 Grafana 仅用于受控本地环境。
- Prometheus 和 Tempo 配置为 24 小时保留。Loki 取决于本机配置和存储。旧窗口可能已过期，优先展示归档。
- 模型有延迟、超时和格式错误。案例与预算固定不保证回答一致。当前恢复仅支持符合条件的 Payment 延迟，其他故障只诊断。
- [离线 CI](.github/workflows/ci.yml) 跑依赖检查、Python 测试、前端 lint 和构建。真实模型、Docker、浏览器、故障与人工审批在本地单独验收。更多见[后端说明](app/README.md)、[评测入口](evaluation/README.md)和[开发规划](docs/三个月按周开发规划_Python_Agent_Java.md)。
