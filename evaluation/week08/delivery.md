# 阶段 E 交付检查

2026-12-16，Windows PowerShell。[首次启动](../../README.md) · [演示脚本与共享样例](demo.md) · [评测结论](results.md) · [离线 CI](../../.github/workflows/ci.yml)

## 本轮验证范围

实测 Python 3.11.9、Node v24.20.0、npm 11.19.0、Docker Compose v5.6.1、Ollama 客户端 0.40.22。Python 版本约束取自[冻结快照](python-freeze.txt)，前端使用 [package-lock.json](../../console/package-lock.json)。

**已提交版本与工作区有差异。** 将 HEAD `afbf6309eee4de6d6f3af40c40ceb044afab4ef0` 用 git archive 导出到空目录后，确认没有 evaluation/run_suite.py。该提交也不包含当前第 8 周评测代码和未提交的 Agent 修改。以下运行结果来自另一个临时目录中的工作区候选源码，不能据此宣称现有 HEAD 已可完整复现。

| 检查 | 本次结果 |
|---|---|
| 副本隔离 | 未复制真实配置、venv、node_modules、旧知识索引、SQLite 或调查归档。用示例配置检查 Compose |
| Python | 按项目约定调用原项目 venv 的解释器，在临时副本执行。pip check 通过，评测 35、Agent 71、应用 35，合计 141 项通过。约束安装已做离线 dry-run，未验证全新 Python 环境安装 |
| 控制台 | 从锁文件执行 npm ci，lint 和 build 通过。使用 Chrome 与 Playwright 的 4 组模拟接口回归通过 |
| 交易栈 | 原主栈占用默认端口。在临时副本单独修改项目名、构建镜像名、宿主机端口和 Alloy 项目过滤器。独立卷完成迁移，Order、Payment、Prometheus、Loki、Tempo 就绪。临时栈已停止，卷保留，主栈未停止 |
| 正常交易与只读采证 | 订单 HTTP 201、PAID、11800 分。按本次请求查到两端各 4 条日志、Order up 一组序列、同链路 9 个 Span。用 EvidenceClient 显式连接临时端口，未将默认 MCP 误指向原主栈 |
| 干净知识库与 API | 从 6 份手册重新建库，18 个块、1024 维。进程内 FastAPI 检查健康、空事件列表和检索均返回 200。创建事件返回 201，重启应用后按 ID 找回 |
| 历史演示 | 按档案检查 c01 的专家路由、补查、订单与支付时序、cf03 的错配、两次恢复验收。时间轴为演示安排，未记录真人现场演讲时长 |

## 正式发布还需验证什么

1. 用户确认并提交候选改动后，记录包含所有脚本、测试、控制台和文档的提交号。用下列命令导出到不存在的新目录，避免混入未跟踪文件。缺少必要入口时先检查该提交。

```powershell
$dest = Join-Path $env:TEMP ("war-room-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dest -ErrorAction Stop
git rev-parse HEAD
git archive --format=zip --output "$dest/source.zip" HEAD
if ($LASTEXITCODE) { throw '导出失败' }
Expand-Archive -LiteralPath "$dest/source.zip" -DestinationPath "$dest/source"
Set-Location "$dest/source"
foreach ($path in 'evaluation/run_suite.py','evaluation/run_rag.py','.github/workflows/ci.yml','README.md') {
    if (-not (Test-Path -LiteralPath $path)) { throw "当前提交缺少 $path" }
}
```

2. 在没有同名项目、旧卷和端口冲突的独立环境按首页安装全新依赖、建库和启动。新环境只用仓库中的示例与新配的本机凭据。恢复涉及真实模型、故障和人工审批，按授权另行验证。阶段 D 已完成的真实实验保留为历史证据。
3. 当前本地验证覆盖了两个 CI 任务的主要命令。仅在推送或发起合并请求后才能确认 GitHub 托管运行结果。本次未提交、推送或触发远程 CI。
4. 本地归档另行保管。分享文档时优先使用 demo.md 的脱敏摘录，保留评测口径和失败案例。运行目录里含本地绝对路径及原始响应，不宜直接对外分发。
