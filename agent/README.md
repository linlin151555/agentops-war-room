# AgentOps War Room 调查、恢复与知识检索

`agent/` 提供单 Agent 和多 Agent 两种调查工作流。一次调查以目标服务、固定时间窗和症状为输入，从 Prometheus、Loki 和 Tempo 只读采证，最后生成带证据引用的 JSON 和 Markdown 报告。业务服务和底层遥测查询见 [交易后端 README](../app/README.md)。

`investigation/` 负责调查，`recovery/` 负责独立验证、审批和执行，`knowledge/` 负责运维手册检索与带引用的问答。[React 控制台](../console/src/App.tsx) 通过 [FastAPI](api.py) 访问这三个模块。

[启动控制台](#第-7-周控制台与知识检索) · [启用恢复](#第-6-周恢复流程) · [联调与评测](scripts/README.md) · [自动化测试](tests/README.md)

## 一次调查怎么跑

```mermaid
flowchart LR
    API["FastAPI<br/>api.py"] --> Service["后台调查<br/>service.py"]
    Service --> Workflow["共用入口<br/>workflow.py"]
    CLI["命令行<br/>scripts/diagnose.py"] --> Workflow
    Workflow -->|single| Single["单 Agent 图<br/>graph.py"]
    Workflow -->|multi| Multi["多 Agent 图<br/>multi_graph.py"]
    Single -->|direct| Direct["tools.py"]
    Single -->|mcp| Client["mcp_client.py"]
    Multi -->|mcp| Client
    Client -->|stdio| Server["mcp_server.py"]
    Direct --> Queries["底层遥测查询<br/>app/observability/queries.py"]
    Server --> Queries
```

| 工作流 | 怎么采证 |
| --- | --- |
| `single` | GLM 在工具和模型轮次预算内选工具，串行采证，再生成报告。 |
| `multi` | 规则 Supervisor 为 Metrics 和 Logs/Traces 分配任务。两条分支并行采证，按任务 ID 合并回执，再按证据 ID 核对归档并去重。有明确依据时最多补查一次。 |

用 `AGENT_WORKFLOW=single|multi` 选择工作流，默认 `single`。单 Agent 支持 `direct` 和 `mcp`。未配置传输时，API 的单 Agent 默认用 `direct`，`diagnose` 默认用 `mcp`。多 Agent 使用 `mcp`，同一次调查内的专家和补查复用一个 MCP 子进程。CLI 的 `--transport` 优先于 `AGENT_TOOL_TRANSPORT`。 [联调脚本 README](scripts/README.md)

通过 API 创建事件会得到 `incident_id`。发起调查后，API 返回 `investigation_id`、工作流和传输方式，可用调查 ID 轮询状态、查询证据和下载报告。CLI 直接运行调查并打印归档路径。两种工作流共用证据结构和报告校验。原始响应保留在磁盘，模型只接收经过筛选和限长的证据投影。报告保存前校验结构、证据归属和原始文件哈希。

### 快速运行

在项目根目录、监控栈已启动且模型已配置时，可以直接运行真实调查。命令省略时间参数时使用最近五分钟。

```powershell
$env:AGENT_WORKFLOW = 'multi'
& .\venv\Scripts\python.exe -m agent.scripts.diagnose --transport mcp --service order --symptom '创建订单出现超时，请调查原因'
```

同一终端将 `AGENT_WORKFLOW` 改为 `single` 即可切回单 Agent。通过 API 切换时，在启动 War Room API 的终端设置工作流和传输方式。 [API 启动与请求示例](../docs/agent/第4周_单Agent诊断MVP_动手实现指南.md#105-你实现后使用的调用命令) · [两种工作流同窗口对照](scripts/README.md#5-第-5-周同窗口对照)

## 实现文件

| 文件 | 负责什么 |
| --- | --- |
| [`__init__.py`](__init__.py) | 声明 `agent` Python 包。 |
| [`api.py`](api.py) | 管理调查和恢复服务的生命周期，提供事件、调查、证据、报告、恢复审批、知识检索与问答接口。 |
| [`investigation/service.py`](investigation/service.py) | 管理后台调查、请求幂等、状态持久化、180 秒调查时限和取消。API 启动时重读历史任务。 |
| [`investigation/workflow.py`](investigation/workflow.py) | 为 CLI 和 API 选择单 Agent 或多 Agent，统一报告保存和终止原因。 |
| [`investigation/graph.py`](investigation/graph.py) | 单 Agent 调查图。支持 direct 和 MCP，限制模型轮次和工具次数。 |
| [`investigation/state.py`](investigation/state.py) | 定义单 Agent 的图状态和两种工作流共用的调用进度，供超时或异常时回填。 |
| [`investigation/multi_graph.py`](investigation/multi_graph.py) | 多 Agent 调查图。负责规则分工、并行合流、条件补查和生成报告草稿。 |
| [`investigation/multi_state.py`](investigation/multi_state.py) | 定义任务计划、专家回执、补查计划及分支回执的 Reducer。 |
| [`investigation/experts.py`](investigation/experts.py) | 实现 Metrics 和 Logs/Traces 专家的只读采证、受限模型选参和错误回执。 |
| [`investigation/multi_evidence.py`](investigation/multi_evidence.py) | 核对归档、去重、按请求或调用链 ID 关联证据，并用规则决定是否补查。 |
| [`investigation/trajectory.py`](investigation/trajectory.py) | 统一写入调查轨迹，记录工具和模型调用的耗时、用量、结果以及中止。 |
| [`investigation/model.py`](investigation/model.py) | 创建聊天模型，维护四个工具名对应的注册表，并为调查模型绑定工具描述。报告模型使用基础聊天模型。 |
| [`investigation/prompts.py`](investigation/prompts.py) | 定义调查和报告提示词，把服务、时间窗和症状组织成初始模型消息。 |
| [`config.py`](config.py) | 从项目根目录的 `.env.agent` 和进程环境读取模型配置，并集中定义 direct 查询使用的本地监控地址。 |
| [`schemas.py`](schemas.py) | 定义事件输入、已保存事件和证据结构，校验服务名、UTC 时间窗、哈希格式及日志查询边界。 |
| [`tools.py`](tools.py) | 提供 direct 模式的四个查询函数，调用共享的底层遥测客户端。 |
| [`mcp_client.py`](mcp_client.py) | 用调查 ID、时间窗和归档根目录启动本地 stdio 子进程，发起工具调用并校验结构化证据。 |
| [`mcp_server.py`](mcp_server.py) | 注册指标、日志、Trace 搜索和 Trace 详情四个只读工具。按本次调查范围查询，在服务端归档结果，并限制 Trace 详情查询只能使用本次已发现的 ID。 |
| [`investigation/projection.py`](investigation/projection.py) | 定义日志和 Span 的可见字段、Trace 候选数上限，以及单条模型证据投影的 12 KiB 字节限制和裁剪规则。 |
| [`storage.py`](storage.py) | 创建调查目录，依据查询和响应计算证据 ID，去重并原子写入原始响应和证据索引。 |
| [`investigation/reporting.py`](investigation/reporting.py) | 解析模型草稿，校验结构、证据引用及哈希，生成 JSON 和 Markdown 报告。报告模型失败或草稿无效时生成降级报告。 |

## 脚本

| 文件 | 负责什么 |
| --- | --- |
| [`scripts/__init__.py`](scripts/__init__.py) | 声明命令行脚本包，可通过 `python -m agent.scripts.<模块名>` 启动各入口。 |
| [`scripts/_smoke.py`](scripts/_smoke.py) | 提供脚本共用的时间窗参数、事件构造和证据归档校验。 |
| [`scripts/smoke_tools.py`](scripts/smoke_tools.py) | 直连真实监控栈采证，检查证据索引和原始文件哈希，全程无需模型。 |
| [`scripts/smoke_mcp.py`](scripts/smoke_mcp.py) | 用一个真实 stdio 会话核对工具清单、非法参数处理和查询归档，全程无需模型。 |
| [`scripts/diagnose.py`](scripts/diagnose.py) | 从共用入口执行单 Agent 或多 Agent 调查，打印调用计数、证据和报告路径。 |
| [`scripts/fault_acceptance.py`](scripts/fault_acceptance.py) | 自动跑基线、注入故障、恢复和复核，用选中的工作流调查故障窗口。支持 `single all`、`multi all`，也可只准备固定窗口。 |
| [`scripts/compare_workflows.py`](scripts/compare_workflows.py) | 在同一事件、时间窗和 MCP 传输下运行单 Agent 和多 Agent，记录各自的预算、耗时、用量和报告状态。 |
| [scripts/recovery_acceptance.py](scripts/recovery_acceptance.py) | 准备真实延迟故障，分步审阅、提交决定并核对恢复写入次数。 |
| [scripts/index_runbooks.py](scripts/index_runbooks.py) | 把 Markdown 手册切分、向量化并保存本地索引。 |
| [scripts/evaluate_week07.py](scripts/evaluate_week07.py) | 跑固定题集，默认评测检索，加 `--ask` 评测带引用的回答。 |

启动命令、依赖和各场景的验收步骤见 [联调脚本 README](scripts/README.md)。

## 测试

| 文件 | 负责什么 |
| --- | --- |
| [`tests/__init__.py`](tests/__init__.py) | 声明自动化测试包，供 `unittest` 发现和按模块运行。 |
| [`tests/fixtures.py`](tests/fixtures.py) | 提供固定时间窗、遥测响应和报告草稿等共用测试数据。 |
| [`tests/test_schemas.py`](tests/test_schemas.py) | 检查事件的服务与时间窗校验、额外字段限制和证据哈希格式。 |
| [`tests/test_tools.py`](tests/test_tools.py) | 检查 direct 查询的入参和投影、空结果与错误、响应大小限制，以及证据校验、去重和写入失败后重试。 |
| [`tests/test_graph.py`](tests/test_graph.py) | 用假模型验证图循环、MCP 连接复用、工具回执、调用预算和报告引用。 |
| [`tests/test_multi_graph.py`](tests/test_multi_graph.py) | 验证跳过分支、逆序回执、证据去重、局部失败和一次补查。 |
| [`tests/test_mcp.py`](tests/test_mcp.py) | 验证四工具白名单、参数拒绝、后端错误、证据归属与时间窗，并检查真实 stdio 子进程能使用自定义归档目录。 |
| [`tests/test_reporting.py`](tests/test_reporting.py) | 验证报告草稿解析、文件生成、跨调查引用拒绝和原始证据篡改时的降级行为。 |
| [`tests/test_service_api.py`](tests/test_service_api.py) | 通过进程内 HTTP 验证调查接口、请求幂等、重启后任务状态，以及超时或关停时保留计数与证据。 |
| [`tests/test_scripts.py`](tests/test_scripts.py) | 验证 CLI 选模式、故障场景调度、固定窗口与单多 Agent 对照记录。 |
| [tests/test_recovery.py](tests/test_recovery.py) | 验证恢复策略、审批冲突、执行幂等及重启补偿。 |
| [tests/test_console_api.py](tests/test_console_api.py) | 验证历史列表、调查隔离、轨迹增量写入和恢复记录鉴权。 |
| [tests/test_knowledge.py](tests/test_knowledge.py) | 验证索引、向量检索、问答引用、降级和评测统计。 |
| [浏览器回归](../console/tests/week07.cjs) | 用 Chrome 操作本地构建页面，模拟接口响应，检查轮询、审批和引用展开。 |

运行命令见 [自动化测试 README](tests/README.md)。

## 运行产物

| 路径 | 记录内容 |
| --- | --- |
| `artifacts/incidents/<inc_...>.json` | API 创建的事件输入。 |
| `artifacts/investigations/<inv_...>/investigation.json` | API 调查的工作流、传输方式、状态、终止原因和调用计数。 |
| `artifacts/investigations/<inv_...>/events.jsonl` | 工具与模型调用的开始和结果、耗时、Token 用量和终止原因。多 Agent 还记录专家路由和合流。 |
| `artifacts/investigations/<inv_...>/evidence.json`、`raw/` | 证据索引和原始查询响应。 |
| `artifacts/investigations/<inv_...>/report.json`、`report.md` | 结构化报告和人工阅读版。 |
| `artifacts/evaluation/week04/` | 故障注入、负载、恢复、报告结论及人工判定记录，也保存仅准备窗口的记录。 |
| `artifacts/evaluation/week05/comparison_*.json` | 单、多 Agent 同窗口对照记录，含预算、耗时、调用数、有效引用数和人工判定。 |
| `artifacts/recovery/`、`artifacts/evaluation/week06/` | 恢复图进度、业务数据库及独立的实验验收记录。 |
| `artifacts/knowledge/index.json` | 手册原文块、来源、向量、模型摘要和切分版本。 |
| `artifacts/evaluation/week07/` | 每次检索或问答的独立 JSON 报告，含逐题结果、来源和耗时。 |

`model_rounds` 统计采证阶段的模型调用，`model_calls` 还计入报告模型调用。用报告里的 `evidence_id` 在 `events.jsonl` 找对应的 `tool_result`，可以核对工具、调用耗时和 `raw_ref`。

## 调查归档与恢复持久化

API 重启后，会从磁盘重新载入事件和已登记的调查。历史调查的状态、已有证据和可下载的报告仍可查询。启动时发现还处于排队或运行中的任务，会将其标记为 `failed`、终止原因为 `server_restarted`。从 CLI 生成的产物可直接打开，API 的调查查询依赖 `investigation.json`。 [后台调查服务](investigation/service.py) · [API 查询路由](api.py)

## 第 6 周恢复流程

默认启动 `agent.api:app` 可使用调查和知识接口，恢复功能关闭。恢复需要显式设置 `WAR_ROOM_MODE=lab-primary`、Token 和审批人，并使用单个 API worker。旧的 `demo` 模式和阶段 A 的模拟 CLI 已移除。无需恢复时取消该变量或设为 `disabled`。启动和审批命令见[第 6 周恢复验收](scripts/README.md#第-6-周恢复验收)。

| 模块 | 职责 |
| --- | --- |
| [recovery/graph.py](recovery/graph.py) 与 [state.py](recovery/state.py) | 编排调查、准备、验证、暂停审批与执行。State 保留可序列化的标识和结果。 |
| [recovery/actions.py](recovery/actions.py) | 校验证据和白名单，生成绑定目标与基线的方案。 |
| [recovery/verification.py](recovery/verification.py) | 调用独立 Compose 环境预演方案。 |
| [recovery/service.py](recovery/service.py) | 调度任务，绑定审批与方案，重启时核对未完成任务。 |
| [recovery/store.py](recovery/store.py) | 保存方案、验证、审批和执行记录，按动作约束重复执行。 |
| [recovery/execution.py](recovery/execution.py) | 审批通过后核对主实验栈状态，恢复 Payment 延迟并复核订单。 |

`artifacts/recovery/live_checkpoints.sqlite` 以 `remediation_id` 为 `thread_id` 保存图进度。`live_recovery.sqlite` 单独保存业务记录。图恢复后仍需核对执行记录和目标状态，防止重复写入。已有实验库和历史演示文件无需删除。验收脚本在 `artifacts/evaluation/week06/` 留存每次操作的快照。

普通调查和恢复任务分别创建。恢复任务会自行发起调查，按返回的 `investigation_id` 查看对应证据。界面上的一次审批按以下顺序处理。

1. 在「验证与审批」连接后，控制台带 `X-War-Room-Token` 请求 `GET /recovery/status`，再按事件查询 `GET /incidents/{incident_id}/remediations`。审批人由服务端的 `WAR_ROOM_ACTOR` 确定。
2. 启动恢复时，`POST /incidents/{incident_id}/remediations` 返回 202。通过 `GET /remediations/{remediation_id}` 查看调查、方案和独立验证结果。进入 `waiting_approval` 后核对目标、配置差异和复核条件。
3. 确认前页面重新读取任务。决定通过 `POST /remediations/{remediation_id}/approval` 提交，绑定动作 ID、验证 ID 和方案摘要。409 表示有冲突，应重新审阅。
4. 202 表示决定已受理。拒绝后任务进入 `rejected`。批准后继续查询执行记录与订单复核结果，以 `completed` 确认成功。遇到 `needs_review`，先核对目标状态和执行记录。

[第 6 周验证、审批与恢复指南](../docs/agent/第6周_验证审批与恢复_动手实现指南.md)

学习资料可按 [第 4 周单 Agent](../docs/agent/第4周_单Agent诊断MVP_动手实现指南.md)、[第 5 周多 Agent](../docs/agent/第5周_多Agent分工与证据聚合_动手实现指南.md) 的顺序复习。

## 第 7 周控制台与知识检索

在项目根目录打开两个 PowerShell 终端。下面的启动方式关闭真实恢复。查看已有归档无需启动交易栈。发起真实调查前需启动交易和监控栈，并在项目根目录的 `.env.agent` 配置聊天模型。若要操作恢复，改用[恢复验收的 API 启动步骤](scripts/README.md#第-6-周恢复验收)，同一端口只启动一个 API。

**终端 1** 启动 FastAPI。

```powershell
$env:WAR_ROOM_MODE = 'disabled'
.\venv\Scripts\python.exe -m uvicorn agent.api:app --host 127.0.0.1 --port 8010 --workers 1
```

**终端 2** 启动控制台。依赖已安装时可跳过第一行。

```powershell
npm.cmd --prefix .\console ci
npm.cmd --prefix .\console run dev
```

打开 [本地控制台](http://127.0.0.1:5173)。[Vite 代理](../console/vite.config.ts) 去掉请求的 `/api` 前缀并转发到 8010。下表使用后端路径。

| 操作 | 后端行为 |
| --- | --- |
| 创建事件、刷新列表 | `POST /incidents` 保存事件并返回 201。刷新时 `GET /incidents` 从后台服务读取事件及按更新时间倒序排列的历史调查。 |
| 启动调查、切换历史 | `POST /incidents/{incident_id}/investigations` 返回 202。页面按调查 ID 轮询 `GET /investigations/{job_id}`，切换任务或到达终态后停止旧轮询。 |
| 核对调查结果 | 同一调查路径下的 `/events`、`/evidence` 和 `/report` 分别提供轨迹、证据和报告。用报告的证据编号定位原始引用。 |
| 验证与审批 | 读取当前事件的恢复历史，按[恢复流程](#第-6-周恢复流程)审阅并提交决定。 |
| 检索手册 | `POST /knowledge/search` 返回相关片段、相似度和来源，全程无需聊天模型。 |
| AI 增强回答、展开引用 | `POST /knowledge/ask` 先检索，有命中才请求聊天模型。点击引用在本次返回的 `hits` 里展开原文，无需再次调用模型。 |

### 知识库如何工作

首次使用先按[建库与评测说明](scripts/README.md#第-7-周知识建库与评测)启动 Ollama 并建库。两条知识接口共用请求体，例如 `{"query":"订单超时但支付稍后完成，应该核对什么？","top_k":3}`。问题最长 500 字符，`top_k` 默认为 3，允许 1 到 10 的整数。

1. [index.py](knowledge/index.py) 按二级标题切分[运维手册](../knowledge/runbooks/)，通过 [embeddings.py](knowledge/embeddings.py) 生成向量，原子写入本地 JSON 索引。
2. [search.py](knowledge/search.py) 将问题向量与知识块逐一计算余弦相似度，按阈值过滤、降序排列并按正文去重。结果可以少于 `top_k`。
3. [rag.py](knowledge/rag.py) 根据命中片段[构造提示词](knowledge/prompts.py)，按 [schemas.py](knowledge/schemas.py) 解析回答，并检查每条建议的引用是否属于本次命中。

问答状态为 `answered` 时可逐条核对引用。`no_hits` 表示没有匹配片段，`insufficient_knowledge` 表示有片段但依据不足，`fallback` 表示生成或校验失败，页面仍可查看手册原文。索引或向量服务不可用时接口返回 503，处理方法见[脚本说明](scripts/README.md#第-7-周知识建库与评测)。

**手册引用与实时证据分开保存。** `chunk_ids` 指向手册片段，调查报告的 `evidence_ids` 指向当前时间窗内的采证记录。检索不会修改调查结论、批准方案或执行恢复。

[第 7 周动手指南](../docs/agent/第7周_最小控制台与知识检索_动手实现指南.md) · [回归与评测记录说明](../evaluation/week07/README.md)
