# Agent 联调脚本

从项目根目录运行。下表的调查脚本可以加 `--help` 查看参数，War Room API 可以保持关闭。[第 6 周恢复验收](#第-6-周恢复验收)需要单独运行 API。

| 脚本 | 测试什么 | 需要 GLM |
| --- | --- | --- |
| [smoke_tools.py](smoke_tools.py) | 通过 direct 工具查询指标、日志和 Trace 搜索，有候选时再读详情，并校验证据索引、归属和原始文件哈希。 | 否 |
| [smoke_mcp.py](smoke_mcp.py) | 启动并复用一个 stdio MCP 子进程，核对四个工具、确认非法指标被拒绝，完成查询并核对真实归档。 | 否 |
| [diagnose.py](diagnose.py) | 从共用入口运行 `single` 或 `multi`，保存报告和轨迹。CLI 的传输默认值为 `mcp`。 | 是 |
| [fault_acceptance.py](fault_acceptance.py) | 一条命令准备基线、运行故障并恢复，再用 `single` 或 `multi` 做 MCP 调查。也可只记录固定窗口。 | 默认需要，`--prepare-only` 时无需 |
| [compare_workflows.py](compare_workflows.py) | 用同一事件和 MCP 依次运行两种工作流，汇总耗时、用量、引用和缺口。 | 是 |
| [index_runbooks.py](index_runbooks.py) | 读取手册，调用 Embedding 服务构建向量索引。 | 否 |
| [evaluate_week07.py](evaluate_week07.py) | 使用固定题集评测 Top-3 检索，按需增加回答与引用检查。 | 仅 `--ask` 且检索有命中时 |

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

先确认项目的 `.env.agent` 或进程环境已配置模型。调查描述和证据投影会发给配置的模型端点。用 `AGENT_WORKFLOW` 选择工作流，缺省为 `single`。传输方式按 `--transport`、`AGENT_TOOL_TRANSPORT`、CLI 默认值 `mcp` 的顺序读取。多 Agent 使用 MCP。

```powershell
$env:AGENT_WORKFLOW = 'single'
& .\venv\Scripts\python.exe -m agent.scripts.diagnose --transport mcp --service order --start $startUtc --end $endUtc --symptom '请搜索 Order 的调用链，选择一条查看详情，并在报告中引用证据。'
$env:AGENT_WORKFLOW = 'multi'
& .\venv\Scripts\python.exe -m agent.scripts.diagnose --transport mcp --service order --start $startUtc --end $endUtc --symptom '请搜索 Order 的调用链，选择一条查看详情，并在报告中引用证据。'
```

终端会打印调查目录、工作流、传输方式、采证模型调用、总模型调用、工具次数和报告状态。调查目录有 `report.json`、`report.md` 和 `events.jsonl`。从报告复制一个 `evidence_id`，在 `events.jsonl` 找到对应的 `tool_result`，可核对工作流、专家、工具和 `raw_ref`。报告降级、证据集合为空或存在工具错误时，命令会留存现有结果并返回非零退出码。成功归档的 `quality="empty"` 也算一份查询记录。

单次 CLI 调查直接运行调查图。同窗口对照会给两组使用和 API 一样的截止时间。HTTP 创建事件、轮询和报告下载见 [API 自动化测试](../tests/README.md)。

## 4. 阶段 F 故障验收

正常流量联调通过后，保持 Docker Compose 运行，并确认 GLM 已配置。在项目根目录执行下面任意一条。

```powershell
# 依次运行三个场景，使用 AGENT_WORKFLOW，未设置时默认 single
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance all

# 显式指定工作流，也可以把 all 换成任意一个场景
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance multi all
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance multi delay
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance multi pool
```

| 场景参数 | 脚本执行内容 | 检查的 Order 错误 |
| --- | --- | --- |
| `delay` | Payment 延迟 4 秒，发 6 个订单，并发 2。 | `PAYMENT_TIMEOUT` |
| `stop-payment` | 停止本项目的 Payment，发 4 个订单，并发 1。 | `PAYMENT_UNAVAILABLE` |
| `pool` | 连接持有 1 秒，同时发 8 个订单。 | `PAYMENT_DB_POOL_TIMEOUT` |

每轮自动检查基线订单，注入故障、发负载并固定 UTC 时间窗。故障步骤报错时也会尝试恢复 Payment。恢复订单通过后，脚本用选中的工作流调用真实 GLM 和 MCP。模式优先级是命令行的 `single` 或 `multi`、`AGENT_WORKFLOW`、默认 `single`。例如先设置 `$env:AGENT_WORKFLOW = 'multi'`，再运行 `fault_acceptance all`，三个场景都会用多 Agent。仅准备同窗口对照时，加 `--prepare-only` 保存窗口和负载结果。

终端会打印工作流、调查目录和验收记录路径。报告在 `artifacts/investigations/<inv_...>/report.json` 和 `report.md`，验收记录在 `artifacts/evaluation/week04/<inv_...>.json`，包含工作流、实际故障、每段负载结果和报告摘要。人工核对报告后填写 `manual_judgment`。未观察到预期的 Order 错误、调查失败或恢复失败会返回非零退出码。

证据后端故障对照可用 `python -m unittest -v agent.tests.test_mcp` 中的模拟 HTTP 503 用例检查。各场景的人工判定依据参见 [第 4 周指南](../../docs/agent/第4周_单Agent诊断MVP_动手实现指南.md#13-三个真实场景怎么验收)。

## 5. 第 5 周同窗口对照

连接池场景只需注入一次。运行准备命令，等恢复完成，复制终端打印的 `window_*.json` 路径。已经有故障验收记录时，也可以沿用其中的窗口。旧记录只有 `window` 时，手动指定 `--service order` 和中性症状即可。

```powershell
& .\venv\Scripts\python.exe -m agent.scripts.fault_acceptance pool --prepare-only
```

下面用准备记录中的服务、窗口和中性症状运行对照。将第一行的路径替换为刚打印的实际路径。

```powershell
$sample = Get-Content -Raw -Encoding UTF8 'artifacts/evaluation/week04/window_实际编号.json' | ConvertFrom-Json
& .\venv\Scripts\python.exe -m agent.scripts.compare_workflows --case $sample.case --service $sample.service_name --start $sample.window.start --end $sample.window.end --symptom $sample.symptom
```

两轮共用同一事件、MCP、模型配置和 180 秒调查时限，各自产生一个调查 ID。场景名称仅写入验收记录。当前单 Agent 最多尝试 8 次工具、调用 4 次采证模型，多 Agent 分别为 5 次和 2 次，两边另各有一次报告模型调用。记录包含这些预算差异，比较结果时也要考虑这一点。

打开终端打印的 `artifacts/evaluation/week05/comparison_*.json`。每轮包含报告状态、工具和模型调用次数、Token 用量、耗时、通过程序校验的去重引用数和证据缺口。SDK 缺少用量时显示 `null`。某轮失败或超时时仍记录实际进度，并继续另一轮。任一轮未完成或报告未通过校验时，命令返回非零退出码。

人工对照两份报告后，在每轮 `manual_judgment` 填写「正确」「部分正确」「错误」或「证据不足」，并在 `comparison_notes` 记录差异。程序核对的是引用的归档完整性，人工判断的是引用是否支持诊断结论。 [第 5 周对照说明](../../docs/agent/第5周_多Agent分工与证据聚合_动手实现指南.md#83-记录对照结果)

## 第 6 周恢复验收

[recovery_acceptance.py](recovery_acceptance.py) 仅用于独占的本地实验栈，会创建真实实验订单、注入 5 秒 Payment 延迟，并在批准后触发恢复。准备和审批分两次运行，脚本不会自动批准。拒绝或中途退出可能保留故障，请先检查当前配置。不要同时运行其他故障实验，日志按实验时间窗统计，无法区分其他人同期的恢复操作。

首次使用时先配置模型。下面的命令从项目根目录运行，仅为全新验证环境生成本机凭据，使用独占创建，遇到已有文件即停止。若已有验证数据库卷，先找回与该卷匹配的原配置，不要重新生成数据库密码。不要展示或提交这两个文件。

```powershell
@'
from pathlib import Path
from secrets import token_hex

root = Path("artifacts/recovery")
root.mkdir(parents=True, exist_ok=True)
env, token = root / "verify.env", root / "api-token.local"
if env.exists() or token.exists():
    raise SystemExit("Existing recovery configuration. No files written.")
with env.open("x", encoding="ascii") as f:
    print("VERIFY_DB_PASSWORD=" + token_hex(24), file=f)
    print("VERIFY_LAB_TOKEN=" + token_hex(32), file=f)
with token.open("x", encoding="ascii") as f:
    print(token_hex(32), file=f)
'@ | .\venv\Scripts\python.exe -
```

已有完整配置时跳过生成步骤。主栈的 Order 等待时间应为 3 秒。先启动两个项目并确认服务健康。

```powershell
docker compose up -d --build
$verifyArgs = @("compose", "--env-file", ".\artifacts\recovery\verify.env", "-p", "agentops-week06-verify", "-f", ".\compose.verify.yaml")
docker @verifyArgs build migrate
docker @verifyArgs up -d --no-build --wait --wait-timeout 120 order
```

在两个窗口分别设置以下变量。第一个窗口启动 API。未设置 `WAR_ROOM_MODE` 时恢复功能关闭，调查与知识接口仍可用。更新代码后请先重启旧 API。`prepare` 在注入故障前会带 Token 请求 `GET /recovery/status`，确认 API 以 `lab-primary` 启动，再检查验证容器。若返回 503，请检查 API 窗口的模式和身份配置。若返回 404，请核对 API 版本和端口。

```powershell
$env:WAR_ROOM_MODE = "lab-primary"
$env:WAR_ROOM_TOKEN = (Get-Content .\artifacts\recovery\api-token.local -Raw).Trim()
$env:WAR_ROOM_ACTOR = "lin"
$env:AGENT_TOOL_TRANSPORT = "mcp"
$env:PYTHONUTF8 = "1"
```

```powershell
.\venv\Scripts\python.exe -m uvicorn agent.api:app --host 127.0.0.1 --port 8010 --workers 1
```

第二个窗口执行准备命令。该命令在目标栈先发 6 笔健康订单，再注入延迟并发 6 笔故障订单，随后创建事件、启动调查与独立验证。只有待审批状态且证据匹配本次故障请求时才成功退出。

```powershell
.\venv\Scripts\python.exe -m agent.scripts.recovery_acceptance prepare --inject-delay
```

### 1. 找到本次任务，查看待审批方案

继续在第二个 PowerShell 窗口、项目根目录操作。换了窗口就先重新设置上面的环境变量，保持 API 运行。**已有任务编号就从这里继续，不要重跑 `prepare`**，否则会再次注入延迟并创建新任务。

在 `prepare` 输出中找到「恢复任务 rem_…」。执行下面第一行后，粘贴 `rem_` 开头的完整编号并回车，不带「恢复任务」、引号或 `.json`。如果当前窗口的 `$rid` 已经正确，可以跳过第一行。

```powershell
$rid = (Read-Host "粘贴 prepare 输出的完整恢复任务编号").Trim()
```

下面的命令只读取原始验收记录 `<rid>.json`，不会提交审批。带 `_approve_` 或 `_reject_` 的文件记录某次提交尝试，不能用来代替原始记录。

```powershell
$digest = $null
$record = Get-Content -LiteralPath ".\artifacts\evaluation\week06\$rid.json" -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
$task = $record.pending
$task.plan | ConvertTo-Json -Depth 8
$task.verification | Select-Object verification_id, passed, reason, plan_digest | Format-List
Write-Output ".\artifacts\investigations\$($task.investigation_id)\report.json"
```

核对 `target_environment` 和 `target` 指向本次主实验栈的 Payment，`expected_before` 到 `desired_after` 只把 `delay_seconds` 从 5 改回 0。对照上面打印的调查报告路径，检查 `evidence_ids`、`matched_request_id` 和方案理由。确认独立验证 `passed` 为 `True`。原始记录是准备时的快照，提交时脚本还会向 API 核对当前任务。

### 2. 从同一份记录读取方案摘要

`plan_digest` 是标识这版方案的 64 位十六进制字符串。**无需手填摘要，也不用输入 1 或 0**。运行下面整块，PowerShell 会把完整值存入 `$digest`。它只用于指定你审阅的方案，批准或拒绝由下一步的子命令决定。

```powershell
if ($record.remediation_id -cne $rid -or $record.outcome -ne "waiting_approval" -or
    $record.binding.plan_digest -cnotmatch '^[0-9a-f]{64}$' -or
    $record.binding.plan_digest -cne $task.plan.plan_digest -or
    $record.binding.plan_digest -cne $task.verification.plan_digest) {
    throw "请停止操作，核对任务编号、原始记录和方案摘要"
}
$digest = $record.binding.plan_digest
Write-Output $digest
```

应看到一整串与 `plan_digest` 一致的字符。若报错或没有输出，先停在这里。

### 3. 批准或拒绝，只执行其中一条

**批准**会触发主实验栈的真实恢复。确认方案符合预期后，整行复制，包括末尾的 `"$digest"`。

```powershell
.\venv\Scripts\python.exe -m agent.scripts.recovery_acceptance approve "$rid" --digest "$digest"
```

**拒绝**会保留故障。如果决定拒绝，只运行下面这条。

```powershell
.\venv\Scripts\python.exe -m agent.scripts.recovery_acceptance reject "$rid" --digest "$digest"
```

| 看到的提示 | 如何处理 |
| --- | --- |
| `argument --digest: expected one argument` | 命令在 `--digest` 处结束，或变量为空。参数解析失败，尚未提交。重新执行第 2 步，再复制完整命令。 |
| `请使用审核过的完整方案摘要` | 传入的值与原始记录不一致。检查 `$rid`，再从对应记录读取摘要。 |
| `任务内容已变化，停止提交` | 停止重试，重新审阅 API 中的当前方案和验证结果。 |

成功时，批准应打印 `completed Payment 恢复写入次数 1`，拒绝应打印 `rejected Payment 恢复写入次数 0`。

脚本会重提相同决定核对幂等性。批准要求复核通过、配置回到健康基线、Payment 日志中成功恢复一次。拒绝要求保持延迟、没有执行记录、成功恢复零次。结果和失败现场分开保存在 `artifacts/evaluation/week06/`。脚本不会清理或重置栈。若实验结束后仍有故障，先用 `python -m app.scripts.lab status` 核对，确认没有其他开关需要保留且无待执行任务时才可手工运行 `python -m app.scripts.lab recover`，该命令会重置三个开关。

## 第 7 周知识建库与评测

下列命令均在项目根目录的 PowerShell 中执行。脚本直接调用 Python 知识模块，不依赖 FastAPI、Vite 或交易实验栈。只想跑离线测试时见[测试 README](../tests/README.md#第-7-周控制台与知识库回归)。

### 1. 准备向量模型并建库

启动本地 Ollama，确认模型已安装。以下命令使用[默认配置](../config.py)。如果 `ollama list` 中没有该模型，先执行 `ollama pull bge-m3:latest`。

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
ollama list
.\venv\Scripts\python.exe -m agent.scripts.index_runbooks
```

[建库脚本](index_runbooks.py) 读取 [knowledge/runbooks](../../knowledge/runbooks/) 下的 Markdown 文件。每份手册包含一级标题、版本、来源和二级小节。成功时打印文档数、知识块数、向量维度、模型摘要和索引路径 `artifacts/knowledge/index.json`。

API 与脚本应使用一致的 `.env.agent` 和环境变量。默认 `EMBEDDING_BASE_URL=http://127.0.0.1:11434`，`EMBEDDING_MODEL=bge-m3:latest`，`EMBEDDING_TIMEOUT_SECONDS=120`，`KNOWLEDGE_MIN_SCORE=0.50`。

- 手册、切分版本、向量模型或模型摘要变化时重新建库。只改检索阈值无需重建。修改配置后重启已运行的 API。
- 接口返回 503 时，`KNOWLEDGE_INDEX_UNAVAILABLE` 优先检查索引文件、模型版本和手册变化，`EMBEDDING_UNAVAILABLE` 优先检查 Ollama 地址、模型和超时。

### 2. 按需选择评测模式

[评测脚本](evaluate_week07.py) 使用独立的 [questions.json](../../evaluation/week07/questions.json)。六份手册各有一道直接问法和一道改写问法，另有三道库外题。评测题不参与建库。

```powershell
# 只评测检索，调用向量模型
.\venv\Scripts\python.exe -m agent.scripts.evaluate_week07

# 可选。检索有命中时向配置的聊天模型发送问题和手册片段，可能产生费用
.\venv\Scripts\python.exe -m agent.scripts.evaluate_week07 --ask
```

默认模式调用 [search_runbooks](../knowledge/search.py)，分别统计预期文档和小节出现在前三条中的次数，以及库外零命中数。`--ask` 调用 [ask_runbooks](../knowledge/rag.py)，需要配置 `AGENT_API_KEY`，另统计库内回答数、库外正确拒答数与降级次数。库外题返回 `no_hits` 或 `insufficient_knowledge` 才算正确拒答，`fallback` 单独统计。`CHECK` 表示该题需复核。

### 3. 查看 GLM 回答和来源

每次跑完会打印报告路径。检索报告为 `artifacts/evaluation/week07/search-<时间戳>.json`，问答报告为同目录的 `ask-<时间戳>.json`。运行过 `--ask` 后，可这样查看最新一份问答报告。

```powershell
$file = Get-ChildItem .\artifacts\evaluation\week07\ask-*.json |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
$report = Get-Content -LiteralPath $file.FullName -Encoding UTF8 -Raw | ConvertFrom-Json
$report.summary
foreach ($case in $report.cases) {
    Write-Host ("[{0}] {1}" -f $case.status, $case.query) -ForegroundColor Cyan
    foreach ($answer in $case.answers) {
        Write-Host $answer.text
        Write-Host ($answer.chunk_ids -join ', ') -ForegroundColor DarkGray
    }
    if (!$case.answers) { Write-Host $case.message }
}
```

`cases[].answers[].text` 保存解析和校验后的回答正文。脚本未保存原始 GLM 响应对象或 Token 用量。按每条建议的 `chunk_ids` 找到同题 `hits[].chunk.chunk_id`，对照 `chunk.text` 核实结论。`ids_valid` 只检查编号归属，`supported_by_source` 初始为 `null`。人工复核后可在报告副本中填入 `true` 或 `false`。更多说明见[评测记录](../../evaluation/week07/README.md)。
