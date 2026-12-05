# Agent 自动化测试

在项目根目录用 PowerShell 运行。测试使用 Python 标准库 `unittest`，通过假模型、`httpx.MockTransport` 和进程内 MCP 服务验证行为。另有一个用例启动真实的 stdio 子进程验证归档路径。文件写入临时目录，因此可以在 Docker 停止时运行，也无需配置 GLM 密钥。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
& .\venv\Scripts\python.exe -m unittest discover -s agent/tests -t . -v
```

最后看到 `OK` 表示本次发现的测试均通过。只运行一个模块时，传模块名。

```powershell
& .\venv\Scripts\python.exe -m unittest -v agent.tests.test_graph
& .\venv\Scripts\python.exe -m unittest -v agent.tests.test_service_api
```

## 各文件验证什么

| 文件 | 验证内容 |
| --- | --- |
| [test_schemas.py](test_schemas.py) | 时间窗转 UTC，拒绝无时区、反向、过长的时间窗，拒绝未知服务、额外字段和无效的原始证据哈希。 |
| [test_tools.py](test_tools.py) | direct 查询使用事件时间窗，拒绝实验控制事件和超限的日志行数，流式拦截超大响应，按 UTF-8 字节裁剪完整记录。另测证据哈希、去重和写入失败后重试。 |
| [test_graph.py](test_graph.py) | 同一次 MCP 调查复用连接。搜索 Trace 后可查详情和 Span 时间线，服务端每次查询只归档一次，回执匹配调用 ID。另测工具调用上限、模型轮次上限和工具失败回执。 |
| [test_reporting.py](test_reporting.py) | 解析 JSON 和 Markdown 代码块，生成两种报告；草稿无效或原文被修改时生成降级报告，拒绝跨调查引用和只靠空证据推断根因。 |
| [test_service_api.py](test_service_api.py) | 通过进程内 HTTP 创建事件、发起调查、查看证据和报告。覆盖重复请求键、并发冲突、未知 ID、后台执行失败、重启恢复和任务引用清理。验证报告模型失败后仍可下载降级报告，以及总时限到达时保留计数和已有证据。 |
| [test_mcp.py](test_mcp.py) | 检查四工具白名单、参数边界、连接关闭、证据归属和固定时间窗。验证真实子进程使用自定义归档目录，以及连接池日志保留诊断字段。 |

`fixtures.py` 保存测试共用的固定时间窗、遥测样本和报告草稿。总时限用例使用假模型触发取消以验证状态和计数。真实 Uvicorn 关机时的进程清理由手工验收，真实监控栈用 [联调脚本](../scripts/README.md) 验证。

## 后端回归

```powershell
& .\venv\Scripts\python.exe -m unittest discover -s app/tests -v
& .\venv\Scripts\python.exe -m pip check
```
