# AgentOps War Room 单 Agent 诊断

`agent/` 是第 4 周的单 Agent 诊断实现。一次调查以目标服务、固定时间窗和症状为输入。GLM 选择只读工具，Agent 从 Prometheus、Loki 和 Tempo 采集证据，最后生成带证据引用的 JSON 和 Markdown 报告。业务服务和底层遥测查询在 [app/](../app/README.md)。

## 一次调查怎么跑

```mermaid
flowchart LR
    API["FastAPI<br/>api.py"] --> Service["后台调查<br/>service.py"]
    Service --> Graph["调查图<br/>graph.py"]
    CLI["命令行<br/>scripts/diagnose.py"] --> Graph
    Graph -->|调用模型| Model["GLM<br/>model.py"]
    Model -->|工具请求或报告草稿| Graph
    Graph -->|direct| Direct["tools.py"]
    Graph -->|mcp| Client["mcp_client.py"]
    Client -->|stdio| Server["mcp_server.py"]
    Direct --> Queries["底层遥测查询<br/>app/observability/queries.py"]
    Server --> Queries
```

通过 API 创建事件会得到 `incident_id`。用它发起调查后，API 立即返回 `investigation_id`，可用该 ID 查询状态、证据和报告。CLI 直接运行调查图。API 默认走 `direct`，设置 `AGENT_TOOL_TRANSPORT=mcp` 后，每次调查会启动并复用一个 MCP 子进程。

两种路径共用证据结构和归档规则。原始查询响应用于复核，模型收到的是按字段筛选且限制大小的证据投影。报告保存前会校验结构、证据归属和原始文件哈希。

## 实现文件

| 文件 | 负责什么 |
| --- | --- |
| [`__init__.py`](__init__.py) | 声明 `agent` Python 包。 |
| [`api.py`](api.py) | 提供 FastAPI 入口，定义创建事件、启动调查、查询状态、查看证据和获取报告的路由。 |
| [`service.py`](service.py) | 管理后台调查、请求幂等、状态持久化、总时限和取消，服务重启时标记遗留任务。 |
| [`graph.py`](graph.py) | 定义“模型决定 → 执行工具 → 继续采证或生成报告”的 LangGraph 流程，切换 direct 和 MCP 路径，限制轮次和工具次数并记录每次工具结果。 |
| [`state.py`](state.py) | 定义图中的消息、证据、已发现 Trace、工具错误和报告草稿。独立的进度对象记录已发起的轮次与工具次数，供超时或异常时回填。 |
| [`model.py`](model.py) | 创建聊天模型，维护四个工具名对应的注册表，并为调查模型绑定工具描述。报告模型使用基础聊天模型。 |
| [`prompts.py`](prompts.py) | 定义调查和报告提示词，把服务、时间窗和症状组织成初始模型消息。 |
| [`config.py`](config.py) | 从项目根目录的 `.env.agent` 和进程环境读取模型配置，并集中定义 direct 查询使用的本地监控地址。 |
| [`schemas.py`](schemas.py) | 定义事件输入、已保存事件和证据结构，校验服务名、UTC 时间窗、哈希格式及日志查询边界。 |
| [`tools.py`](tools.py) | 提供 direct 模式的四个查询函数，调用共享的底层遥测客户端。 |
| [`mcp_client.py`](mcp_client.py) | 用调查 ID、时间窗和归档根目录启动本地 stdio 子进程，发起工具调用并校验结构化证据。 |
| [`mcp_server.py`](mcp_server.py) | 注册指标、日志、Trace 搜索和 Trace 详情四个只读工具。按本次调查范围查询，在服务端归档结果，并限制 Trace 详情查询只能使用本次已发现的 ID。 |
| [`projection.py`](projection.py) | 定义日志和 Span 的可见字段、Trace 候选数上限，以及单条模型证据投影的 12 KiB 字节限制和裁剪规则。 |
| [`storage.py`](storage.py) | 创建调查目录，依据查询和响应计算证据 ID，去重并原子写入原始响应和证据索引。 |
| [`reporting.py`](reporting.py) | 解析模型草稿，校验结构、证据引用及哈希，生成 JSON 和 Markdown 报告。报告模型失败或草稿无效时生成降级报告。 |

## 脚本

| 文件 | 负责什么 |
| --- | --- |
| [`scripts/__init__.py`](scripts/__init__.py) | 声明命令行脚本包，可通过 `python -m agent.scripts.<模块名>` 启动各入口。 |
| [`scripts/_smoke.py`](scripts/_smoke.py) | 提供脚本共用的时间窗参数、事件构造和证据归档校验。 |
| [`scripts/smoke_tools.py`](scripts/smoke_tools.py) | 直连真实监控栈采证，检查证据索引和原始文件哈希，全程无需模型。 |
| [`scripts/smoke_mcp.py`](scripts/smoke_mcp.py) | 用一个真实 stdio 会话核对工具清单、非法参数处理和查询归档，全程无需模型。 |
| [`scripts/diagnose.py`](scripts/diagnose.py) | 从命令行调用真实模型执行一次调查，支持 direct 和 MCP，打印证据和报告路径。 |
| [`scripts/fault_acceptance.py`](scripts/fault_acceptance.py) | 自动跑基线、注入故障、记录时间窗、恢复和复核，再通过 MCP 调查故障窗口并写入验收记录。 |

启动命令、依赖和各场景的验收步骤见 [联调脚本 README](scripts/README.md)。

## 测试

| 文件 | 负责什么 |
| --- | --- |
| [`tests/__init__.py`](tests/__init__.py) | 声明自动化测试包，供 `unittest` 发现和按模块运行。 |
| [`tests/fixtures.py`](tests/fixtures.py) | 提供固定时间窗、遥测响应和报告草稿等共用测试数据。 |
| [`tests/test_schemas.py`](tests/test_schemas.py) | 检查事件的服务与时间窗校验、额外字段限制和证据哈希格式。 |
| [`tests/test_tools.py`](tests/test_tools.py) | 检查 direct 查询的入参和投影、空结果与错误、响应大小限制，以及证据校验、去重和写入失败后重试。 |
| [`tests/test_graph.py`](tests/test_graph.py) | 用假模型验证图循环、MCP 连接复用、工具回执、调用预算和报告引用。 |
| [`tests/test_mcp.py`](tests/test_mcp.py) | 验证四工具白名单、参数拒绝、后端错误、证据归属与时间窗，并检查真实 stdio 子进程能使用自定义归档目录。 |
| [`tests/test_reporting.py`](tests/test_reporting.py) | 验证报告草稿解析、文件生成、跨调查引用拒绝和原始证据篡改时的降级行为。 |
| [`tests/test_service_api.py`](tests/test_service_api.py) | 通过进程内 HTTP 验证调查接口、请求幂等、重启恢复、超时计数和报告模型失败后的降级输出。 |

运行命令见 [自动化测试 README](tests/README.md)。

## 调查产物

| 路径 | 记录内容 |
| --- | --- |
| `artifacts/incidents/<inc_...>.json` | API 创建的事件输入。 |
| `artifacts/investigations/<inv_...>/investigation.json` | API 调查的状态、终止原因和调用计数。 |
| `artifacts/investigations/<inv_...>/events.jsonl` | 每次实际工具尝试的名称、调用 ID、传输方式和结果。 |
| `artifacts/investigations/<inv_...>/evidence.json`、`raw/` | 证据索引和原始查询响应。 |
| `artifacts/investigations/<inv_...>/report.json`、`report.md` | 结构化报告和人工阅读版。 |
| `artifacts/evaluation/week04/<inv_...>.json` | 阶段 F 的故障注入、负载、恢复、报告结论及人工判定记录。 |
