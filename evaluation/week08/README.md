# 第 8 周评测 · 阶段 A 基线

2026-12-16，在 Windows PowerShell 下验证。冻结范围为 Python 项目当前行为。后续如改动提示词、规则、模型、预算或检索设置，给新结果另编号，保留旧报告和失败记录。

## 复现起点

- main，`afbf6309eee4de6d6f3af40c40ceb044afab4ef0`。检查前仅 [总体规划](../../docs/三个月按周开发规划_Python_Agent_Java.md) 有未提交修改。应用、Agent、控制台源码和锁文件、6 份手册、第 3 周答案与第 7 周题集已跟踪。本目录是新增文件，尚未提交。正式跑分时另记包含评测代码的提交和工作区状态。
- Python 3.11.9，见 [112 项本机依赖快照](python-freeze.txt)。FastAPI 0.162.0、Uvicorn 0.54.0、LangGraph 1.2.25、MCP 2.3.0、langchain-openai 1.8.5、SQLAlchemy 2.0.55。快照仅描述本机 venv，未验证全新安装。
- Node v24.20.0、npm 11.19.0、Vite 8.4.3、Docker Compose v5.6.1。[前端锁文件](../../console/package-lock.json) SHA-256 为 `3DFFC93B51BDE4EE7FB8206B6A2750CC8BFD26A355DFC7BD1CD5426E0267AF5F`。
- [有效配置](../../agent/config.py) 中 glm-5.4 走 openai 协议适配器，单请求 60 秒，重试 0。单次调查限时 180 秒。未指定工作流和传输时 API 使用 single/direct，diagnose 使用 single/mcp。multi 只支持 MCP。

| [已有对照](../../agent/scripts/compare_workflows.py) | 工具尝试上限 | 采证模型轮次上限 | 额外报告调用上限 |
| --- | ---: | ---: | ---: |
| single | 8 | 4 | 1 |
| multi | 5 | 2 | 1 |

两者共用事件、UTC 窗口和 MCP，顺序运行。单 Agent 在 [图内](../../agent/investigation/graph.py) 限制轮次和工具，多 Agent 由专家结构和 [补查条件](../../agent/investigation/multi_evidence.py) 约束。多 Agent 的 2 是对照脚本记录的结构上限。仅改记录不会改变执行。model_calls 包括报告调用，SDK 未返回的 Token 用量保留 null。当前数据不能当作等预算结果。

## 已执行的两组回归

所有命令均从项目根目录执行。离线部分只需一个 PowerShell，现有依赖、Chrome 和 Playwright。无需 Docker、Ollama 或 GLM，无真实审批、故障或订单。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$env:WAR_ROOM_MODE = 'disabled'
.\venv\Scripts\python.exe -m pip check
.\venv\Scripts\python.exe -m unittest discover -s agent/tests -t .
.\venv\Scripts\python.exe -m unittest discover -s app/tests -t .
npm.cmd --prefix .\console run build
if ($LASTEXITCODE -eq 0) { node .\console\tests\week07.cjs }
```

依赖检查通过，Agent 71/71，app 35/35（含 Payment 条件恢复），构建成功写入 console/dist，浏览器模拟接口 4/4 组。每条退出码应为 0。app README 的 34 项计数已过时。

### 真实服务启动

本次 Docker Desktop 最初未启动。核对新项目六个卷均与旧卷分离、端口空闲后，在一个终端用缓存镜像启动。以下命令仅用于该隔离项目，再次启动会复用其测试卷。先确认没有其他栈使用相同端口。迁移只针对隔离库。没有重建镜像，未核实缓存镜像与 HEAD 一致。

```powershell
docker compose config --quiet
docker compose -p week08a1216 up -d --no-build --pull never
docker compose -p week08a1216 ps -a
foreach ($path in '8001/ready','8002/ready','9090/-/ready','3100/ready','3200/ready','3000/api/health') {
    Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$path" -TimeoutSec 5 | Select-Object StatusCode
}
docker compose -p week08a1216 stop
```

migrate 退出 0，PostgreSQL、Order、Payment 健康，Prometheus 和 Grafana 就绪。Loki、Tempo 首次 503，单独重新启动两者后每 2 秒检查，分别第 10、9 次返回 200。两者按顺序检查，次数不能直接比较启动耗时。Alloy、Collector 只核对运行状态。未验证端到端遥测。已停止隔离项目，保留容器和卷。

### 真实 API 重启与控制台

一个终端，保持 8010、5173 空闲。无需交易栈或模型。运行以下命令，看到两行相同的 OK、调查 ID 和证据 ID 且退出码为 0 即通过。

```powershell
.\venv\Scripts\python.exe -m evaluation.check_restart
```

[脚本](../check_restart.py) 复制 Python 源码、一个事件及其已完成调查的必要归档至临时目录。启动 Vite 和单 worker Uvicorn，关闭恢复。[Chrome 检查](../check_history.cjs) 通过 Vite 代理访问真实 API，核对报告、证据 JSON 与磁盘一致，检查页面选中任务、摘要和证据编号。停止 API 再启动一次，重复读取。结束后关闭进程并清理临时副本。首次脚本遗漏 app 包，补齐后两次均通过。

本次为 `inv_1ee66b916de9472e8856ef7bb23d20e7` 和 `ev_06e5b4747066a2a7848e09ef`。未验证原始证据语义或真实审批。普通运行中任务重启后标记 failed/server_restarted，见 [调查测试](../../agent/tests/test_service_api.py)。待审批、批准后重启以及写后崩溃的补偿由 [恢复测试](../../agent/tests/test_recovery.py) 使用临时 SQLite 和模拟目标验证。

## 知识索引与历史成绩

索引 `artifacts/knowledge/index.json`，2026-12-15T09:39:48.440052Z，markdown-v1，18 块与手册一致，1024 维。bge-m3:latest 摘要 `7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab`，超时 120 秒，阈值 0.50，Top-3。

默认 Ollama 清单为空。以下为本机临时方案，使用已有模型目录，无需下载、重建索引或更改配置文件。终端 1 保持运行，结束后 Ctrl+C。

```powershell
$env:OLLAMA_MODELS = 'E:\Ollama\model'
$env:OLLAMA_NOPRUNE = '1'
$env:OLLAMA_HOST = '127.0.0.1:11439'
ollama serve
```

终端 2 在项目根目录执行纯检索。启动知识 API 时也要在该终端设置同一地址。

```powershell
$env:PYTHONUTF8 = '1'
$env:EMBEDDING_BASE_URL = 'http://127.0.0.1:11439'
.\venv\Scripts\python.exe -m agent.scripts.evaluate_week07
```

报告均位于 `artifacts/evaluation/week07/`。本次 `search-20261216T034359061681Z.json` 文档与小节各命中 12/12，库外零命中 3/3。临时服务已停止。

历史 `ask-20261215T122034693828Z.json` 库内生成 12/12，库外拒答 3/3，降级 0。65 条建议的 supported_by_source 均为 null。未重跑付费问答，正确率待独立复核。后续只在副本中标注。检索题、标准答案、注入参数和恢复记录不得进入调查输入。
