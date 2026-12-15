# 第 7 周回归与知识评测

在项目根目录打开 Windows PowerShell。下面的命令可以分组执行，无需启动 FastAPI、Vite 开发服务器或真实恢复环境。

## 后端回归

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
.\venv\Scripts\python.exe -m unittest agent.tests.test_console_api agent.tests.test_knowledge
```

这 12 个用例使用临时目录、临时 SQLite 和模拟模型。无效引用与超时用例会产生预期警告，以最后的 OK 为准。要连同原有审批冲突、幂等和补偿测试一起跑，另开一个测试终端执行以下命令。

```powershell
$env:WAR_ROOM_MODE = 'disabled'
.\venv\Scripts\python.exe -m unittest discover -s agent/tests -t .
.\venv\Scripts\python.exe -m unittest app.tests.test_recovery
```

## 浏览器回归

需要本机 Chrome 和已安装依赖的 console。脚本读取 dist，在浏览器内拦截请求，模拟审批冲突，不会提交真实审批。

```powershell
npm.cmd --prefix .\console run build
if ($LASTEXITCODE -eq 0) { node .\console\tests\week07.cjs }
```

本机可复用 Codex 自带的 Playwright。其他环境若提示找不到 playwright，在根目录执行 `npm.cmd install --prefix .\console\tests --no-save --package-lock=false playwright@1.62.1` 后重试。

## 真实检索与可选问答

保持本地 Ollama 和建库用的 Embedding 模型可用。手册或模型已变更时，先运行 `.\venv\Scripts\python.exe -m agent.scripts.index_runbooks` 重建索引。

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
.\venv\Scripts\python.exe -m agent.scripts.evaluate_week07
```

默认只检索。每份手册有直接问法和改写问法各一道，另有三道库外题。预期文档和小节位于 [questions.json](questions.json)，不进入知识索引。第 8 周另留未参与调参的新题。

需要评估回答时运行 `.\venv\Scripts\python.exe -m agent.scripts.evaluate_week07 --ask`。有命中时会把问题和检索片段发送给配置的聊天模型，可能产生费用。

每次生成独立的 UTF-8 报告，保存在 `artifacts/evaluation/week07/`。在 PowerShell 中查看最近一次结果可以运行

```powershell
$file = Get-ChildItem .\artifacts\evaluation\week07\*.json | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$report = Get-Content -LiteralPath $file.FullName -Encoding UTF8 -Raw | ConvertFrom-Json
$report.summary
$report.cases[0] | ConvertTo-Json -Depth 10
```

- 文档和小节命中分别统计预期来源是否出现在前三条。库外零命中只衡量检索。问答模式下，库外题返回 no_hits 或 insufficient_knowledge 计为正确拒答，fallback 单独统计。
- CHECK 表示该题需要复核，不会中断整批评测。耗时按题计，包含检索，问答模式还包含生成。
- 问答报告中 ids_valid 只核对引用归属。逐条对照 answers 中的 chunk_ids 和 hits 中对应的 chunk.text，确认原文能否支持完整结论，在报告副本里将 supported_by_source 从 null 改为 true 或 false。未复核保持 null。
