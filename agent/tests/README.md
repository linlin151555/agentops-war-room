# Agent 自动化测试

在项目根目录用 PowerShell 运行。测试使用 Python 标准库 `unittest`，通过假模型、`httpx.MockTransport` 和进程内 MCP 服务验证行为。另有一个用例启动真实的 stdio 子进程验证归档路径。文件写入临时目录，因此可以在 Docker 停止时运行，也无需配置 GLM 密钥。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
& .\venv\Scripts\python.exe -m unittest discover -s agent/tests -t . -v
```

最后看到 `OK` 表示本次发现的测试均通过。只运行一个模块时，传模块名。

```powershell
& .\venv\Scripts\python.exe -m unittest -v agent.tests.test_graph
& .\venv\Scripts\python.exe -m unittest -v agent.tests.test_multi_graph
& .\venv\Scripts\python.exe -m unittest -v agent.tests.test_service_api
```

## 第 6 周恢复回归

在项目根目录运行，不需要 Docker、真实订单或模型密钥。

```powershell
.\venv\Scripts\python.exe -m unittest -v agent.tests.test_recovery app.tests.test_recovery
```

- [恢复策略和 API](test_recovery.py) 使用临时调查目录、业务 SQLite 和 LangGraph Checkpoint。测试选择 `lab-primary` 构图，替换外部调查、MCP、Docker 和目标客户端，保持与实际 API 相同的图和持久化路径逻辑。另测默认关闭恢复、拒绝旧模式、预检鉴权和验证配置路径。覆盖动作白名单、归档归属和哈希、审批身份、错误摘要、并发批准、拒绝、验证失败、目标变化、请求超时以及复核失败。
- `test_resume_after_approval_commit` 在审批提交后跳过调度，重开 FastAPI 生命周期验证补偿。用例 `test_crash_after_put_before_checkpoint` 在独立子进程模拟目标写入后强制退出，再打开原数据库。应只回读和复核，不得再次 PUT。退出码 73 是该子进程预设的断点。
- [Payment 条件写入](../../app/tests/test_recovery.py) 使用临时迁移数据库和实际 ASGI 路由，覆盖错误凭据、环境、延迟不符、其他故障开关、非法字段、成功恢复与重复写入冲突。

这些测试没有访问目标实验栈。真实订单和 Payment 日志的检查见[第 6 周验收步骤](../scripts/README.md#第-6-周恢复验收)。

## 第 7 周控制台与知识库回归

### 后端接口与知识链路

在项目根目录执行以下命令，只运行第 7 周新增的两个测试模块。全量 `unittest discover` 已包含这两组。

```powershell
.\venv\Scripts\python.exe -m unittest -v agent.tests.test_console_api agent.tests.test_knowledge
```

这 12 个用例使用临时文件、临时 SQLite、进程内 FastAPI、固定向量和模拟聊天响应。无需启动 API、Docker、Ollama 或配置 GLM。模拟无效引用和超时时会出现警告，最终以 `unittest` 汇总为准。

| 场景 | 检查点 |
| --- | --- |
| [事件与调查](test_console_api.py) | 空列表、重载后按事件分组和按时间排序、跨调查证据与轨迹隔离、未知调查返回 404。 |
| 轨迹并发读取 | 将最后一行截断在中文 UTF-8 字符中间，只读取先前完整行。补齐后再次请求，应看到完整记录。 |
| 恢复历史 | 缺少令牌返回 401，未知事件返回 404，历史包含已完成任务且不会混入其他事件的任务。审批并发与冲突由[第 6 周回归](#第-6-周恢复回归)覆盖。 |
| [索引与检索](test_knowledge.py) | 检测索引缺失、损坏、手册变化和模型摘要变化。重建失败保留旧文件。检查相似度排序、阈值、去重、Top-K 与向量维度。 |
| 问答与评测 | 纯检索和无命中跳过聊天模型。有效引用正常返回，空回答表示依据不足。伪造或重复引用、格式错误和超时保留原文并降级。检查 422、503 和拒答统计。 |

### 浏览器交互

[week07.cjs](../../console/tests/week07.cjs) 独立于 Python 测试。需要已安装前端依赖、本机 Chrome 和 Playwright。脚本优先查找本地 Playwright，也可复用本机 Codex 自带版本。若提示找不到模块，见[依赖说明](../../evaluation/week07/README.md#浏览器回归)。

```powershell
npm.cmd --prefix .\console run build
if ($LASTEXITCODE -eq 0) { node .\console\tests\week07.cjs }
```

四组检查分别覆盖列表失败后重试与空状态、切换调查与终态停止轮询、中文引用展开、审批连点只发送一次及 409 后回查。脚本还检查令牌未写入浏览器本地和会话存储。看到四行 `OK` 即通过。

脚本加载本地 `console/dist` 并拦截网络请求，无需启动 Vite 或 FastAPI，也不会执行真实审批。真实检索、GLM 问答和引用支持度检查见[第 7 周评测](../scripts/README.md#第-7-周知识建库与评测)。

## 各文件验证什么

| 文件 | 验证内容 |
| --- | --- |
| [test_schemas.py](test_schemas.py) | 时间窗转 UTC，拒绝无时区、反向、过长的时间窗，拒绝未知服务、额外字段和无效的原始证据哈希。 |
| [test_tools.py](test_tools.py) | direct 查询使用事件时间窗，拒绝实验控制事件和超限的日志行数，流式拦截超大响应，按 UTF-8 字节裁剪完整记录。另测证据哈希、去重和写入失败后重试。 |
| [test_graph.py](test_graph.py) | 从共用入口运行单 Agent，验证同一次 MCP 调查复用连接、Trace 时间线、工具回执与事件关联。另测工具与模型上限，以及工具失败和空结果。 |
| [test_multi_graph.py](test_multi_graph.py) | 验证跳过专家、逆序回执、证据去重和一次报告保存。覆盖日志后端 503、已采到证据后详情失败、同会话单次补查及预算耗尽。 |
| [test_reporting.py](test_reporting.py) | 解析 JSON 和 Markdown 代码块，生成两种报告；草稿无效或原文被修改时生成降级报告，拒绝跨调查引用和只靠空证据推断根因。 |
| [test_service_api.py](test_service_api.py) | 通过进程内 HTTP 验证请求去重、并发冲突、非法工作流组合、降级报告和重启恢复。覆盖多 Agent 合流前超时或关停时保留计数、已有证据和轨迹终态。 |
| [test_mcp.py](test_mcp.py) | 检查四工具白名单、参数边界、连接关闭、证据归属和固定时间窗。验证真实子进程使用自定义归档目录，以及连接池日志保留诊断字段。 |
| [test_scripts.py](test_scripts.py) | 验证 CLI 工作流切换、故障验收模式的优先级与三个场景的调度、同窗口比较记录、Token 汇总和比较超时时保留进度。 |
| [test_console_api.py](test_console_api.py) | 控制台历史数据、轨迹读取与恢复鉴权。 |
| [test_knowledge.py](test_knowledge.py) | 索引失效、检索、问答降级、引用及评测统计。 |

`fixtures.py` 保存测试共用的固定时间窗、遥测样本和报告草稿。超时与关停用例让一个专家已保存指标，另一个专家仍在等待时触发取消。真实 Uvicorn 关机时的进程清理由手工验收，真实监控栈及第 5 周同窗口对照用 [联调脚本](../scripts/README.md) 验证。

## 后端回归

```powershell
& .\venv\Scripts\python.exe -m unittest discover -s app/tests -v
& .\venv\Scripts\python.exe -m pip check
```
