# 第 8 周：冻结 Python 版本、评测与演示动手实现指南

一笔订单返回 504，单 Agent 说 Payment 很慢，多 Agent 说证据不足。谁的判断更好？先找出两个工作流看到的时间窗、拿到的证据和消耗的预算，再回看这笔支付最后发生了什么。第 8 周用这种方式检查前七周的成果，让另一个人也能复现你的判断。

[八周开发规划](../三个月按周开发规划_Python_Agent_Java.md#第-8-周冻结-python-版本评测与演示) · [第 5 周调查对照](第5周_多Agent分工与证据聚合_动手实现指南.md) · [第 6 周受控恢复](第6周_验证审批与恢复_动手实现指南.md) · [第 7 周控制台与知识检索](第7周_最小控制台与知识检索_动手实现指南.md)

## 1. 本周要做出什么

本周冻结已有功能，优先修复无法启动、历史记录丢失、证据串用、错误审批和重复执行等会改变结论的问题。保留当前轮询、文件索引、单个 API worker 和 Payment 延迟恢复的范围。新增代码主要放在评测、测试与复现脚本中。

最后交付三样东西：能在干净环境启动的 Python 演示版，一套可以重复运行的评测脚本，以及能从汇总表追到原始报告和证据的评测记录。用 5～8 分钟现场讲清一次诊断、一次受控恢复和一个失败案例。

### 本周用到的 Agent 知识

| 知识 | 动手时要能回答的问题 |
| --- | --- |
| 规则基线 | 固定查几项信号就能判断的故障，模型增加了什么价值？ |
| 配对实验 | 同一个案例跑两次，怎样避免两种方法看到不同的故障？ |
| 开发集与保留集 | 哪些问题可以用来调规则和提示词？何时才打开保留集成绩？ |
| 证据支持度 | 文件哈希正确、引用编号存在，为什么仍可能推断错根因？ |
| 拒答和误报 | 已经观测到正常交易、没有拿到遥测、工具调用失败，各应如何记录？ |
| 副作用与复核 | 审批接口返回 202 后，凭什么认定只恢复了一次且交易真的恢复？ |

## 2. 先读懂可以复用的代码

| 入口 | 这周重点读什么 |
| --- | --- |
| [故障验收](../../agent/scripts/fault_acceptance.py) 与 [负载脚本](../../app/scripts/load.py) | `SCENARIOS`、`run_case` 如何建立基线、注入故障、固定 UTC 窗口和恢复。 |
| [已有评测答案](../../evaluation/week03/expected_answers.json) | 三类故障的区分信号。文件只给评测者使用。 |
| [同窗口对照](../../agent/scripts/compare_workflows.py) | `measure` 管一次运行，`compare` 顺序跑两种工作流。已有耗时、引用、Token 和失败记录。 |
| [调查入口](../../agent/investigation/workflow.py)、[单 Agent](../../agent/investigation/graph.py)、[多 Agent 补查](../../agent/investigation/multi_evidence.py) | 找到真正执行预算检查的位置，以及终止原因如何写入报告。 |
| [只读 MCP 联调](../../agent/scripts/smoke_mcp.py)、[证据归档](../../agent/storage.py) | 规则基线复用相同的查询权限、时间窗和原始证据保存方式。 |
| [报告校验](../../agent/investigation/reporting.py) 与 [执行轨迹](../../agent/investigation/trajectory.py) | `verified_raw_ref`、`validate_references` 和 `tool_result` 分别能证明什么。 |
| [恢复验收](../../agent/scripts/recovery_acceptance.py) 与 [恢复服务](../../agent/recovery/service.py) | 对照审批摘要、实际写入次数、任务终态与复核结果。 |
| [知识评测](../../agent/scripts/evaluate_week07.py) 与 [题集说明](../../evaluation/week07/README.md) | 区分命中、生成、拒答、降级及原文是否支持建议。 |

## 3. 建议的文件和实现顺序

下面是建议新增的文件。仓库已有的命令可以直接运行，第 8 周入口和参数需在相应阶段实现。先用一条开发案例把数据走通，再批量运行。

| 阶段 | 建议时间 | 主要产物 | 做到什么就停 |
| --- | --- | --- | --- |
| A | 4 小时 | `evaluation/week08/README.md` | 记录版本、启动方式、现有预算与回归结果。 |
| B | 5 小时 | [B2 教程](B2_故障案例与窗口准备.md) · `evaluation/cases.json`、`evaluation/expected.json`、`evaluation/prepare.py` | 能从一次实验产出干净的调查输入和独立验收记录。 |
| C | 7 小时 | [三方法对照](C_规则基线与等预算对照.md)、[固定证据回放](C4_固定证据回放与鲁棒性.md) | 完成调查调度、预算和回放的离线验证。 |
| D | 6 小时 | `evaluation/score.py`、`evaluation/week08/results.md` | 单独评分，汇总诊断、知识检索和恢复，解释至少一个失败。 |
| E | 5 小时 | 根目录 `README.md`、`.github/workflows/ci.yml`、演示提纲 | 在新环境照文档复现，完成一次计时演示。 |

建议让准备、调查、评分三个进程分别读取不同文件。下图中只有中间一条路径进入调查。

```text
实验配置 → 负载与故障脚本 → 实测错误、请求编号、恢复结果 ───────┐
                      └→ 服务、起止时间、症状 → 三种方法 → 报告 ├→ 评分与人工复核
预期答案、判定依据 ─────────────────────────────────────────┘
```

## 4. 阶段 A：冻结当前版本并检查启动路径

### 4.1 先记录可以复现的起点

所有命令在 Windows PowerShell 中从项目根目录运行。每个新终端先进入同一个目录。使用现有虚拟环境。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
git status --short
git rev-parse HEAD
.\venv\Scripts\python.exe --version
node --version
npm.cmd --version
docker compose version
```

若工作区有修改，单独的 Git 提交号不足以复现。先核对要交付的源码、手册、题集和前端锁文件是否都已纳入版本控制，保存可复现的提交后再开始正式评测。不要提交真实密钥、Token、数据库和原始业务日志。

在评测说明里写下提交号、依赖版本、模型名称、请求超时与重试、工具传输方式、预算、知识索引的模型摘要和切分版本。可用 `.\venv\Scripts\python.exe -m pip freeze` 查看本地实际版本。[requirements-agent.txt](../../requirements-agent.txt) 包含范围依赖，保留本次验证过的版本清单，避免日后重装时把依赖变化当成模型变化。

### 4.2 做两组回归

**第一组：离线测试与构建。** 逐条检查退出状态。浏览器测试需要 Chrome 和 Playwright，安装方式见[自动化测试说明](../../agent/tests/README.md#第-7-周控制台与知识库回归)。

```powershell
$env:WAR_ROOM_MODE = 'disabled'
.\venv\Scripts\python.exe -m unittest discover -s agent/tests -t .
.\venv\Scripts\python.exe -m unittest discover -s app/tests -t .
npm.cmd --prefix .\console run build
if ($LASTEXITCODE -eq 0) { node .\console\tests\week07.cjs }
```

**第二组：真实启动与重读。** 按[交易后端说明](../../app/README.md)准备本地配置，启动 Docker Desktop。在终端 1 执行：

```powershell
docker compose up -d --build
docker compose ps
.\venv\Scripts\python.exe -m uvicorn agent.api:app --host 127.0.0.1 --port 8010 --workers 1
```

终端 2 启动控制台：

```powershell
Invoke-RestMethod 'http://127.0.0.1:8010/health'
npm.cmd --prefix .\console run dev
```

在 [控制台](http://127.0.0.1:5173) 打开一条已完成调查，记下调查 ID、报告和一个证据编号。没有历史记录时先按 [Agent README](../../agent/README.md) 配置模型，用有真实流量的时间窗跑一条。停止并重启终端 1 的 API，刷新后按原编号核对。普通调查在运行时中断会标为 `server_restarted`，待审批的恢复任务另有 SQLite Checkpoint，两种行为分开验收。

**完成判据**：有一个能重现的代码版本、两组回归的实际结果和已知问题列表。启动失败先定位到具体服务，暂缓批量评测。

## 5. 阶段 B：准备六个故障配置和两个对照

### 5.1 复用已有窗口的原理（旧版命令可选，B2 无需重复注入）

仅在自己独占的本地主实验栈操作。确认没有待执行恢复任务，没有其他负载或需要保留的故障开关。[现有脚本](../../agent/scripts/fault_acceptance.py) 会先重置实验故障，再发真实实验订单。即使带 `--prepare-only`，仍会注入故障并尝试恢复，只跳过模型调查。

```powershell
.\venv\Scripts\python.exe -m app.scripts.lab status
.\venv\Scripts\python.exe -m agent.scripts.fault_acceptance delay --prepare-only
```

输出应包含基线订单、故障时间窗、预期错误的实测次数和恢复检查。确认退出码为 0，再读取本轮记录。下面按修改时间取最新文件，先和终端打印的路径核对。

```powershell
$file = Get-ChildItem .\artifacts\evaluation\week04\window_*.json |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
$file.FullName
$sample = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
$sample | Select-Object case, window, observed_order_error_count, service_name, symptom
```

`window_*.json` 同时含有故障参数和预期错误，不能整份传给模型。第 8 周新增的准备脚本要从中按白名单构造 [IncidentCreate](../../agent/schemas.py)，只复制 `service_name`、`start`、`end` 和中性 `symptom`。统一使用“请检查这个时间窗内的订单交易情况”，避免提示词提前暗示故障。

### 5.2 冻结案例矩阵

下表是起始实验设计。前一列复用第 4 周配置，后一列仅改变一个因素。保留配置的效果需要实测，不能预填成功。数量和并发分别表示订单总数和同时发起的请求数。

| 故障家族 | 开发配置 | 保留配置建议 | 准备脚本核对的 Order 错误 |
| --- | --- | --- | --- |
| Payment 响应延迟 | 4 秒，6 笔，并发 2 | 5 秒，6 笔，并发 2 | `PAYMENT_TIMEOUT` |
| Payment 不可用 | 停止 Payment，4 笔，并发 1 | 停止 Payment，6 笔，并发 1 | `PAYMENT_UNAVAILABLE` |
| Payment 连接池等待 | 持有 1 秒，8 笔，并发 8 | 持有 1 秒，8 笔，并发 6 | `PAYMENT_DB_POOL_TIMEOUT` |

另加两个对照，单独统计：

- **正常窗口**：不注入故障，6 笔订单，并发 2。确认订单成功且能查到对应的健康遥测。期望 `no_anomaly_observed`。
- **证据不足**：在测试专用的只读工具适配器里让三种方法都只看到同一份有限数据，例如仅有 Order 504，缺少下游日志、指标和 Trace。期望 `insufficient_evidence` 并说明缺口。标明这是受控模拟，单列结果，不与真实故障窗口合计。所有工具均失败时另记执行失败。

六个配置仍然只有三个故障家族。保留集检查同一故障在参数变化时能否识别，不能据此推断对全新故障的表现。先用开发集定规则、提示词和评分口径，冻结后再跑保留集。若看过结果再调参，原案例转入开发集，另准备未使用的配置。

### 5.3 新增准备脚本时先处理失败路径

复用现有 `run_lab` 和 `run_load`，把变化的参数从常量中取出。不要让案例文件直接指定任意命令。只允许已支持的三种实验动作和经过校验的负载参数。按以下顺序写：

1. 用不含答案的编号标记本轮，例如 `c01`。记录主栈配置、基线订单和时间。基线失败就停止。
2. 在 `try` 中注入、发负载、等待遥测采集并固定 UTC 窗口。在 `finally` 中恢复本次实验。单独保存注入和清理异常，恢复失败立即停止后续实验。
3. 检查实测错误次数和恢复订单。没出现目标故障的样本标记为“未复现”，保留记录，不能算作 Agent 诊断错误。查询不到已过期的旧窗口时重新准备。
4. 在 `artifacts/evaluation/<批次>/<编号>/` 分开写入 `incident.json` 和 `operator.json`。前者只含四个调查字段，后者保存实验参数、请求编号、原始负载路径与清理结果。评分器最后读取 `expected.json`。

**完成判据**：任选一个开发案例，能从实测订单追到遥测，复核恢复后的交易，并确认模型与 MCP 只能看到允许的输入。

## 6. 阶段 C：让三种方法调查同一个窗口

> 阶段 C 只开发和验证接口。下文真实故障准备、真实模型调查、合成回放对照及各项正式评测统一留到阶段 D 开发结束后安排。不要提前生成会过期的窗口。阶段 D 先用临时样本开发评分器。

### 6.1 先跑已有的两种工作流

继续使用阶段 B 读取了 `$sample` 的终端，确认模型已配置、遥测仍在保留期内。以下命令会调用真实聊天模型并消耗额度。显式转换时间，避免 PowerShell 将日期按本地格式传给 Python。

```powershell
$start = ([DateTimeOffset]$sample.window.start).ToUniversalTime().ToString('o')
$end = ([DateTimeOffset]$sample.window.end).ToUniversalTime().ToString('o')
.\venv\Scripts\python.exe -m agent.scripts.compare_workflows --case c01 --service order --start $start --end $end --symptom '请检查这个时间窗内的订单交易情况。'
```

打开打印的 `artifacts/evaluation/week05/comparison_*.json`，先比较 `limits`，再看 `runs`。找出两个不同的 `investigation_id`，回到各自的 `artifacts/investigations/<id>/`，依次打开 `report.json`、`evidence.json` 和 `events.jsonl`。命令退出码非零也要检查是否已经保存了某一轮的失败现场。

### 6.2 写一个不用模型的规则基线

规则基线用预先写好的查询和判断顺序给出结论。它可以访问同一套只读 MCP 工具，在同一窗口检索真实信号。禁止读取故障开关、实验脚本输出、`operator.json`、标准答案或其他方法写好的报告。

先在 [MCP 客户端](../../agent/mcp_client.py) 的 `open_mcp_client` 会话中调用 `call_evidence`，固定查 Order 日志、Payment 日志和 Payment 的 `up` 指标。检查一次真实归档的 `observations` 结构，再写字段提取器。为每条判断保留参与判定的证据 ID 和缺失信号。

| 可观察到的组合 | 规则可以给出的判断 | 容易误判的地方 |
| --- | --- | --- |
| Order 等待支付超时，匹配同一请求的 Payment 完成日志显示耗时超过等待上限 | Payment 响应延迟 | 单独一个 504 无法区分下游慢和其他超时。 |
| Order 连接 Payment 失败，故障时段 Payment 的 `up` 明确为 0 | Payment 不可用 | 查询失败或空序列不能当作数值 0。 |
| Order 返回连接池等待错误，Payment 同窗存在相应的等待超时日志 | Payment 连接池等待超时 | 不能进一步断言发生了连接泄漏。 |
| 能看到本批次正常请求、支付完成，相关观测未见异常 | `no_anomaly_observed` | 没有拿到请求数据不能证明业务正常。 |
| 只有表面症状，或信号互相矛盾 | `insufficient_evidence` | 写明还需要核对的日志、指标或 Trace。 |

例如 504 对应的 Order 日志时间为 T，Payment 同一请求的完成时间晚于 T。先用 `request_id` 确认属于同一次调用，再比较持续时间和实际配置的等待上限。即使能证明付款响应慢，也不能推断付款一定失败。

### 6.3 统一预算，再批量运行

当前 [compare_workflows.py](../../agent/scripts/compare_workflows.py) 对两组都设置 180 秒时限，使用同一 MCP 传输和模型配置。单 Agent 上限为 8 次工具尝试、4 轮采证模型，多 Agent 为 5 次工具尝试、2 轮采证模型，两侧各另有 1 次报告调用。阶段 C 的第一次运行只能说明默认配置的表现。

做等预算对照时，建议以 5 次工具尝试、2 轮采证模型、1 次报告调用和 180 秒为共同上限。规则方法同样限制工具次数和时间，不调用模型。按以下顺序实现：

1. 检查 [graph.py](../../agent/investigation/graph.py) 的实际调用入口、[multi_evidence.py](../../agent/investigation/multi_evidence.py) 的补查条件与 [workflow.py](../../agent/investigation/workflow.py) 的终止判断。若需改主体代码，只为单 Agent 增加可传入的预算，默认运行仍保持原值。让执行检查、终止原因和输出记录使用同一份配置。
2. 用假模型一次请求多个工具，验证到上限后不再调用。分别检查超时、某个工具失败、报告生成失败时是否保留已采到的证据。只修改结果文件中的 `limits` 无法约束真实调用。
3. 新入口只接收干净的调查输入和运行配置。每轮为每种方法建立独立归档，复用 `measure` 的计时与失败捕获。规则结果直接写结构化记录，不能再借助聊天模型润色。
4. 对相同窗口轮换执行顺序，记录实际开始时间，避免总让最后一组受遥测过期影响。若数据已变化，在结果里说明。需要严格相同的输入时，另做固定证据回放并单列统计。
5. 先单跑一个开发案例检查用量。正式评测可让六个配置各跑一次，其中每个家族预先选一个关键配置跑满三次。这样每种方法共 12 次故障窗口调查，另计两个对照。重复运行衡量输出稳定性，同一窗口不能当成三个独立故障。

建议每轮完成立即落盘，批次中断后只补缺失的运行。可用 `批次 / 案例编号 / 方法 / 重复序号` 定位文件。记录模型配置、预算、状态、终止原因、调查 ID、报告状态、耗时、工具尝试和失败、模型调用、输入及输出 Token、证据编号、缺失证据。SDK 没返回的用量保留 `null`。

**完成判据**：同一窗口有三份可追踪结果。故意让一轮失败，其他轮仍能继续。若只完成默认预算对照，表头明确写出预算差异，等预算实验标记为待完成。

## 7. 阶段 D：评分、复盘失败与验证恢复

先按 [独立评分与效果分析教程](D_独立评分与效果分析.md) 开发并通过 [离线测试](../../evaluation/test_score.py)。完成后再统一安排正式评测。历史报告仅在副本或单独标注文件中复核。

### 7.1 把报告完成和根因正确分开

等本批调查结果保存后，评分脚本才读取操作记录与答案。先隐藏方法名，人工阅读报告和证据，再按运行 ID 合并评分。当前报告的 `conclusion` 只区分可能根因、证据不足和未观测到异常。具体故障家族需要结合 `summary` 和 `hypotheses` 判定，不能只搜索关键词。

给每轮另存一条评分记录，至少包含运行 ID、判定、引用是否支持、理由和原始报告相对路径。原始报告保持不变。判定可用“正确、部分正确、错误、证据不足、执行失败”。只有根因匹配且关键判断得到原始证据支持才记为正确。

| 指标 | 怎么计算 |
| --- | --- |
| 故障诊断正确率 | 有充分支持的正确轮数 / 已确认复现的计划调查轮数。超时和执行失败保留在分母中，缺跑项注明未完成。 |
| 正常误报 | 正常对照中错误给出故障原因的次数 / 正常对照次数。另列证据不足及失败次数。 |
| 证据不足处理 | 受限对照中明确说明依据不足且指出缺口的次数 / 受限对照次数。 |
| 引用完整性 | 逐轮对证据 ID 去重，核对本次归属、原文件和哈希。有效引用数 / 总引用数。没有引用时写“不适用”。 |
| 结论支持度 | 人工逐条对照原文，记录有依据的关键判断数 / 已复核判断数，另列未复核数。 |
| 代价与可靠性 | 分方法报告耗时中位数、工具失败数与尝试数、Token 用量和缺失用量的轮数。另列超时与未复现数。 |

按开发集和保留集分表，保留原始计数。先按案例比较，再看总体，避免被重复次数较多的配置主导。小样本下如实写“本次 2/3”，不要推断多 Agent 在所有场景都更好。

选一条失败记录，按 `报告假设 → evidence_ids → evidence.json → raw_ref → 原始响应` 回查，再读 `events.jsonl`。标明究竟是场景没复现、工具没取到数据、证据投影丢失关键信息，还是模型拿到信息后推断错误。若全部真实案例都通过，可展示标注清楚的受控失败。

### 7.2 独立复核知识问答

第 7 周已有的 15 道题作为开发集。打开最近一次真实问答报告，无需重复调用 GLM：

```powershell
$askFile = Get-ChildItem .\artifacts\evaluation\week07\ask-*.json |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
$ask = Get-Content -LiteralPath $askFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
$ask.summary
$ask.cases[0] | ConvertTo-Json -Depth 10
```

逐条把 `answers[].chunk_ids` 映射到同题 `hits[].chunk.chunk_id`。例如原文只要求检查日志，回答却直接断言数据库连接池耗尽，这条引用就不支持结论。在报告副本填写 `supported_by_source`，未审保留 `null`。统计时分别列出文档命中、小节命中、有效拒答、模型降级和人工支持度。

新增少量未用来调参的问题，包含中文口语改写、容易混淆的相邻故障和库外题。放在 `evaluation/questions.json`，不要加入手册目录。现有评测脚本固定读取第 7 周题集，若要自动跑新题，给它增加可选题集路径和独立输出目录，并保留旧命令默认行为。答案、文档 ID 和预期小节只供评分，模型只接收问题和检索片段。

### 7.3 恢复效果单独验收

阶段 B 脚本的 `finally` 清理只说明实验栈被重置。受控恢复要单独演示完整的调查、验证、审批和复核。

1. 确保前一轮清理完成。停止阶段 A 的普通 API，按[第 6 周恢复验收](../../agent/scripts/README.md#第-6-周恢复验收)启动主栈、独立验证栈和 `lab-primary` 单 worker API，使用本地令牌和已配置的审批人。
2. 在配置好身份的第二个终端只运行一次准备命令。该命令创建实验订单并注入 5 秒延迟，可能在待审批时保留故障。

```powershell
.\venv\Scripts\python.exe -m agent.scripts.recovery_acceptance prepare --inject-delay
```

3. 保存 `remediation_id`。在控制台找回对应事件和恢复任务，核对请求、证据、独立验证、方案摘要以及 Payment 延迟从 5 秒改到 0 秒的差异。等待审批期间重启同一配置的 API，按原 ID 找回任务，不能再次运行准备命令。
4. 人工决定批准或拒绝。通过页面提交一次，或按脚本说明完成摘要核对与幂等性验收，选择一种入口。批准会修改主实验栈。拒绝保留故障，复核后再按第 6 周说明清理。
5. 将任务终态、实际成功写入次数、订单成功数、耗时和复核结果另列。批准成功需 `completed`、成功写入一次且复核通过。拒绝应为 `rejected`、写入零次。遇到 `needs_review` 停止重试，先核对目标状态与执行记录。

**完成判据**：能分别说明诊断是否正确、手册是否支持建议、恢复是否真正生效。三项有各自的分母和原始依据。

## 8. 阶段 E：交付一个别人能重放的版本

### 8.1 从空目录复现

更新[项目首页](../../README.md)，让首次使用者从一个入口找到启动、配置、演示、停止和故障清理步骤。用新的工作目录或另一台机器验证，只使用已提交的文件，不复制旧的虚拟环境、知识索引、SQLite 或调查归档。若复用同一台机器，先确认没有端口和 Compose 项目冲突，避免影响原实验数据。

| 顺序 | 首次运行者要做的事 | 可观察的成功信号 |
| --- | --- | --- |
| 1 | 记录实测 Python、Node、Docker Compose 和 Ollama 版本。按[后端说明](../../app/README.md)建立 `venv`，用 `.\venv\Scripts\python.exe -m pip install -r requirements-agent.txt` 安装含后端与测试的依赖。 | `.\venv\Scripts\python.exe -m pip check` 通过。 |
| 2 | 参考 [.env.example](../../.env.example) 和 [.env.agent.example](../../.env.agent.example) 创建本地配置。已存在的配置不能覆盖。 | `docker compose config --quiet` 通过，文档和终端截图中没有密钥。 |
| 3 | 启动交易和观测栈，发一笔订单，再运行[只读工具联调](../../agent/scripts/README.md#2-先跑不调用模型的工具联调)。 | 能从新请求查到日志、指标及可用的 Trace。 |
| 4 | 按[知识建库说明](../../agent/scripts/README.md#第-7-周知识建库与评测)准备模型与索引，运行 `npm.cmd --prefix .\console ci`，按阶段 A 启动 API 和控制台。 | 从空列表创建事件，发起调查，刷新后找回报告，点击知识引用看到手册原文。 |
| 5 | 按阶段 D 单独准备验证环境与恢复身份。 | 能找回待审批任务，查看复核结果，实验结束后确认故障已清理。 |

首页架构图至少画清三条路径：交易服务怎样产生遥测，Agent 怎样只读采证并查手册，恢复服务怎样隔离验证并在审批后执行。注明单机文件归档、单 worker、外部模型依赖、遥测保留期和当前只支持恢复 Payment 延迟等限制。

### 8.2 最小 CI 与结果归档

建议在 `.github/workflows/ci.yml` 设置推送和合并请求触发的两个独立任务。先本地跑通对应命令，再写工作流。

- **Python**：使用实测版本，安装 [requirements-agent.txt](../../requirements-agent.txt)，执行 `pip check` 和阶段 A 的两条单元测试命令。保持恢复关闭。测试无需真实 Token、Docker 或模型密钥。
- **控制台**：按 [package-lock.json](../../console/package-lock.json) 执行 `npm.cmd --prefix .\console ci`、`npm.cmd --prefix .\console run lint` 和 `npm.cmd --prefix .\console run build`。这里列的是 Windows 命令，选择相应的运行环境。浏览器回归需另备 Chrome 和 Playwright。
- **本地验收**：真实模型、故障注入、独立验证和人工批准留在专用实验环境。普通 CI 不注入故障，不读取本机令牌。

[.gitignore](../../.gitignore) 默认忽略 `artifacts/` 和 `docs/weekly_result/`。原始记录留在本地，按批次另行保存。仓库里的 `evaluation/week08/results.md` 放脱敏汇总、复现命令、版本、失败复盘和可共享样例。给共享样例附上必要的脱敏证据摘录，避免读者只能看到指向你本机的路径。原文件与脱敏副本分别保存，不能用改写后的内容验证原哈希。

### 8.3 排练一次 7 分钟演示

| 时间 | 操作 | 要说清楚的判断 |
| --- | --- | --- |
| 0:00～0:45 | 展示正常订单和架构图 | 哪些服务产生事实，哪些组件只能读取。 |
| 0:45～2:00 | 进入故障事件，展示调查进度和专家回执 | 哪些任务并行，为什么需要补查。 |
| 2:00～3:15 | 从报告定位一条原始日志，关联 Payment 请求 | 为什么 504 不能直接认定支付失败。 |
| 3:15～4:00 | 在知识库提问、打开引用 | 知识建议与本次实时证据的区别。 |
| 4:00～5:45 | 展示独立验证、人工决定、执行记录与订单复核 | 如何确认方案没变、只写入一次且恢复有效。 |
| 5:45～7:00 | 对照三种方法，展示一次证据不足或失败 | 哪个判断有依据，什么场景仍然做不到。 |

提前准备好一次完整运行的归档。模型或容器启动耗时过长时，明确切换到历史记录讲解，注明调查和恢复任务编号。只有确实完成的实验才能进入结果表。

## 9. 常见卡点

| 现象 | 先检查什么 |
| --- | --- |
| 旧窗口查不到日志 | 检查时区、遥测保留期与服务名。归档存在不代表后端仍保留原时间窗。 |
| 两种方法记录了相同预算，调用次数却越界 | 看工具实际发出前的检查，尤其是模型一次请求多个工具时。 |
| 每个案例都答得很准 | 检查症状、文件名、工具投影、提示词有没有暴露场景名、实验开关或答案。 |
| 评分脚本只读到了成功报告 | 从预先确定的运行清单逐条关联，补记超时、缺跑和缺文件，避免只遍历 `report.json`。 |
| 评测全部通过，换一台机器却启动失败 | 查未跟踪源码、依赖版本、被忽略的配置、需重建的索引及独立验证环境。 |
| 审批通过，订单仍失败 | 核对执行记录、目标当前配置和复核负载。审批受理与交易恢复是两个状态。 |

## 10. 完成标准与今天的起点

- [ ] 新环境按首页说明完成启动、正常交易、真实调查和一次受控恢复。
- [ ] 三个故障家族共有 6～9 个配置，正常与证据不足对照单列，未复现案例有记录。
- [ ] 开发集和保留集分开，调查输入未包含测试答案，关键配置有重复运行结果。
- [ ] 规则、单 Agent、多 Agent 使用可核对的预算，展示根因、引用、失败、耗时和用量差异。
- [ ] 检索命中、问答支持度、实际恢复写入与订单复核各自有依据。
- [ ] 最小 CI 通过，脱敏结果可分享，保留一份失败复盘和可在 5～8 分钟内讲完的演示提纲。

今天先做 4.1 和 4.2。把当前版本、启动命令、失败位置以及复现结果写进评测说明。等这一步稳定，再用阶段 B 的一个延迟窗口跑通三种方法。
