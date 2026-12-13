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

`fixtures.py` 保存测试共用的固定时间窗、遥测样本和报告草稿。超时与关停用例让一个专家已保存指标，另一个专家仍在等待时触发取消。真实 Uvicorn 关机时的进程清理由手工验收，真实监控栈及第 5 周同窗口对照用 [联调脚本](../scripts/README.md) 验证。

## 后端回归

```powershell
& .\venv\Scripts\python.exe -m unittest discover -s app/tests -v
& .\venv\Scripts\python.exe -m pip check
```
