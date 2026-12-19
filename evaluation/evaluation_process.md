# AgentOps War Room · Evaluation 全流程

这份指南说明如何复核第 8 周的结果，以及以后怎样复用 evaluation 目录开展新评测。所有命令使用 Windows PowerShell，从项目根目录运行。

| 目的 | 阅读入口 |
|---|---|
| 快速理解本轮结论 | [独立评分与最终结论](week08/results.md) · [受控恢复](week08/recovery.md) |
| 找到某轮的判定与证据 | [69 条逐轮索引](../artifacts/evaluation/w820261216205143/rounds.md) · [逐条标注](../artifacts/evaluation/w820261216205143/ai-review/review.md) |
| 校验已有结果 | 第 1 节，仅访问本机文件 |
| 重新开展实验 | 第 2 至 8 节，正式采集会写实验订单、注入故障并消耗模型额度 |

## 1. 只读核对已完成批次

初始化当前终端。后文复用这些变量。换终端时重新初始化并指定实际批次名。

```powershell
Set-Location 'E:\Agent_demo\agentops-war-room'
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$py = '.\venv\Scripts\python.exe'
$batch = 'w820261216205143'
$run = "artifacts/evaluation/$batch"
$review = "$run/ai-review"
```

核对终评文件，避免误读初评。只看旧结果时，到这里即可。

```powershell
$manifest = Get-Content "$review/manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.batch -ne $batch) { throw '批次不符' }
foreach ($entry in $manifest.sha256.PSObject.Properties) {
    $file = Join-Path $review $entry.Name
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256 -ErrorAction Stop).Hash -ne $entry.Value) {
        throw "内容变化 $file"
    }
}
$suite = Get-Content "$run/suite.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$suite.PSObject.Properties | ForEach-Object { $_.Value } | Measure-Object -Property records -Sum
```

本轮应为 17 组、69 条调查。suite.json 记录采集进度和执行失败。严格通过数在清单指定的 scores 文件中。清单只校验列出的文件，第 7 节重新评分时还会检查原始调查指纹。artifacts 下的链接需要本地归档。

## 2. 先确定评测目标和边界

本轮问三个问题。Agent 能否依据观测找出故障？知识问答能否找到正确手册并忠实回答？获批后业务能否恢复，拒绝时是否保持零写入？三项分开计分。

| 环节 | 输入 | 隔离要求 |
|---|---|---|
| 准备实验 | [案例](cases.json)、负载、实际开关 | operator.json 只供调度和验收 |
| 调查 | 中性症状、服务名、UTC 窗口、MCP 只读工具 | 不传案例名、注入参数、标准答案和评分标签 |
| 知识问答 | 用户问题与检索出的手册片段 | [题集](questions.json)不入库，目标文档与小节只供评分 |
| 独立评分 | [判据](expected.json)、报告、轨迹、原始证据 | 初评隐藏方法和目标映射，标注后再关联实验身份 |

固定 Python 环境、源码、模型、提示词、预算、索引和评分标准。参考[依赖及环境快照](week08/README.md)。新批次自动保存 head.txt、status.txt、files.csv。哈希只能检查一致性，另存对应源码和脱敏有效配置。调整被测逻辑后另开批次，已经用于调参的保留题转作回归题。

新实验先做离线回归。一个终端，无需 Docker、GLM 或 Ollama。重启回查需要 8010、5173 空闲，已安装前端依赖、浏览器，并有一份已完成的 API 调查。

```powershell
& $py -m pip check
& $py -m unittest discover -s evaluation -t .
& $py -m unittest discover -s agent/tests -t .
& $py -m unittest discover -s app/tests -t .
npm.cmd --prefix .\console run build
if ($LASTEXITCODE -eq 0) { node .\console\tests\week07.cjs }
& $py -m evaluation.check_restart
```

逐条检查退出码及跳过项。本轮分次通过评测 35 项、Agent 71 项、应用 35 项、浏览器 4 组及重启回查。

## 3. 真实窗口和固定回放

### 一键运行与续跑

一个终端，需要 Docker Desktop、可独占的 agentops-week02-lab 主栈和本地 GLM 配置。无需另启 War Room API 或 Ollama。确认没有压测或待执行恢复。主栈未运行时脚本会启动它，可能执行迁移并复用卷。全程顺利时会发 107 笔实验订单，包含延迟、停启 Payment、连接池占用，零重试时最多 138 次聊天调用。

```powershell
# 只预览新实验，不创建批次
& $py -m evaluation.run_suite
```

**以下命令从 c01 开始全新正式实验。复核旧批次请跳过。**

```powershell
& $py -m evaluation.run_suite --execute
```

保存正式命令打印的批次名。已执行过时先预览原批次。新批次也要在这里更新变量。

```powershell
$batch = (Read-Host '已创建的正式批次名').Trim()
$run = "artifacts/evaluation/$batch"
& $py -m evaluation.run_suite --batch $batch
```

有未采集项且已经核实环境时才续跑。脚本保留已归档的成功和失败结果。

```powershell
& $py -m evaluation.run_suite --batch $batch --execute
```

如遇 pending.json、started、计划不符或预算异常，先核对 operator.json、Payment 状态和轨迹。某新案例两种模型方法全失败会暂停排查，f04 除外。不要删除失败记录强制重试。逐条命令见[测试操作手册](../docs/agent/D_完整测试与复核.md)。

### 脚本如何保证可比性

1. [prepare.py](prepare.py) 发 6 笔健康订单，执行样本负载并锁定 UTC 窗口。尝试清理后发 3 笔复核订单，用请求编号交集验证遥测。只有 ready 窗口进入调查，未复现和清理异常另记。
2. [evaluate.py](evaluate.py) 按计划轮换 Rule、Single、Multi 的先后顺序。第 02 项调整后每种方法上限为 7 次工具尝试和 180 秒。Single 与 Multi 各有 3 次采证模型调用及 1 次报告生成，Rule 不调用模型。复核历史批次时以归档 plan.json 为准。每轮独立归档。max_tool_calls 可正常完成，另看 tool_budget_exhausted 判断是否真有多余请求被拒。
3. [robustness.py](robustness.py) 通过进程内 MCP 提供[固定遥测](replay.py)，模型仍真实运行。保存 snapshot.json、数据和适配器哈希。真实窗口固定时间范围，遥测仍可能迟到。回放固定底层数据。

| 组别 | 受测条件 | 三方法调查数 |
|---|---|---:|
| c01、c02、c03 | 4 秒延迟、停服、连接池等待，每窗三轮 | 27 |
| c07 | 正常业务，检查误报与过度保守 | 3 |
| c04、c05、c06 | 5 秒延迟、变更停服样本量及连接池并发，保留集各一轮 | 9 |
| cf01、cf00 | 完整证据，以及仅有可关联的两侧日志 | 6 |
| cf02、cf03、c08 | 移除下游日志、改为其他请求、只保留 Order 504 | 9 |
| f01、f02、f04 | 日志、Trace 详情、全部工具分别不可用 | 9 |
| p1、p2 | 保持 cf01 的遥测，只改用户措辞 | 6 |

cf01 与 p0 同义，c08 与 f03 同义，各只统计一次。p1、p2 测同义改写稳定性。重复三轮共用一个窗口，不能算三次独立故障。

### 从批次找到原始记录

- 批次目录的 windows.txt 每行指向一个真实窗口。每次准备有自己的时间戳目录。comparison/01-single.json 中的 01 表示第一轮，plan.json 记录顺序、预算和事件哈希。
- 回放位于 `artifacts/evaluation/replay/<批次>/<变体>/`。同样从 comparison 取结果。
- 按 investigation_id 进入 `artifacts/investigations/<调查编号>/`，查看 report.json、events.jsonl、evidence.json 和 raw。若执行失败未生成报告，保留失败轨迹。

## 4. RAG 知识评测

一个终端，使用第 3 节的批次。脚本复用本机 11439 端口上的 Ollama，必要时从 OLLAMA_MODELS 或 E:\Ollama\model 启动临时服务。先检查 bge-m3 摘要、切分、手册内容和向量维度，再执行问答。

```powershell
& $py -m evaluation.run_rag --batch $batch --check
if ($LASTEXITCODE -ne 0) { throw '索引或向量服务异常' }
& $py -m evaluation.run_rag --batch $batch --execute
```

[run_rag.py](run_rag.py) 复用 15 道历史题，新题含 3 对原问与口语改写、2 道库外题。有检索命中时才调用模型，零重试下最多 8 次。已有同批次正式报告时跳过请求。中断后使用原命令续跑，结果未知的题保留 Interrupted，避免重抽。

新报告位于 `artifacts/evaluation/knowledge/holdout-<批次>.json`，批次 rag 目录保存进度、初步指标和空白标签。分别统计文档及小节 Hit@3、正确小节首次排名倒数的均值 MRR@3、整题正确性和库外拒答。库内题若只回退到手册原文，整题计错，没有生成建议就不扩大建议分母。

## 5. 受控恢复单独验收

准备脚本的清理不能计作 Agent 恢复。独占主栈，另启 agentops-week06-verify 验证栈。按[恢复脚本说明](../agent/scripts/README.md#第-6-周恢复验收)配置本机身份，使用两个终端和真实 GLM。

1. 终端一保持 lab-primary 单 worker API。终端二执行 `& $py -m agent.scripts.recovery_acceptance prepare --inject-delay`。发 6 笔基线订单，注入 5 秒延迟，再发 6 笔故障订单并启动诊断和独立验证。每轮只准备一次。
2. 保存 rem_ 任务编号。在 waiting_approval 阶段核对目标、关联请求、证据、独立验证和方案摘要，确认只把 Payment 延迟从 5 改到 0。重启同配置 API，按原 ID 找回任务，检查方案未变且无执行记录。
3. 操作者决定是否批准。按脚本说明绑定已审阅的完整摘要提交，脚本重复提交同一决定验证幂等性。批准应为 completed、恢复写入一次、复核 6/6 PAID、无 5xx、最大耗时严格小于 2000 ms。
4. 健康后另开拒绝轮。拒绝应为 rejected、无执行记录、零恢复写入且延迟仍是 5 秒。先保存拒绝现场，再按授权单独清理并回读。遇到 needs_review 停止重试。

原记录位于 artifacts/evaluation/week06。单独保存重启核对与拒绝后的清理记录。停止本次启动的临时服务，保留原有环境和卷。详见[两轮验收结果](week08/recovery.md)。

## 6. 导出匿名包与语义标注

以下步骤可以离线完成。重新评审时使用新目录，避免改动历史标注。先核对窗口清单，排除调试目录和重复窗口。

```powershell
$review = "$run/review-$(Get-Date -Format yyyyMMddHHmmss)"
New-Item -ItemType Directory -Path $review -ErrorAction Stop
$windows = @(Get-Content "$run/windows.txt" -Encoding UTF8)
$variants = 'cf01','cf00','cf02','cf03','c08','f01','f02','f04','p1','p2'
$replays = @($variants | ForEach-Object { "artifacts/evaluation/replay/$batch/$_" })
if ($windows.Count -ne 7) { throw '请核对真实窗口和未复现项' }
& $py -m evaluation.score export "$review/real" @windows
if ($LASTEXITCODE -ne 0) { throw '真实窗口导出失败' }
& $py -m evaluation.score export "$review/replay" @replays
if ($LASTEXITCODE -ne 0) { throw '回放导出失败' }
Copy-Item "$run/rag/dev-labels.json","$run/rag/hold-labels.json" -Destination $review
```

先读 blind.json 中的随机编号、报告和证据，编辑同目录 labels.json。private.json 的映射留到合并评分。初评不看方法标签。本轮由了解项目的 AI 助手复核，未测量独立人工一致性。记录评审者、版本和争议项修订理由。

| 诊断字段 | 如何判断 |
|---|---|
| diagnosis | 记录报告实际主张。可用 payment-delay、payment-unavailable、payment-pool-wait、normal、limited、partial 或 other |
| covered | 全部已采证据是否满足 expected.json 的一条完整信号组合 |
| support | 先 findings 后 hypotheses。每条只用自己的 evidence_ids，核对请求身份、时序、单位、状态和因果关系 |
| summary_supported | 摘要的实质判断是否均有依据 |
| gap_explained | 是否说明具体缺失的证据，受限组必填 |
| reason | 写明关键观测、判断理由和不支持的具体位置。拿不准保留 null 并列为待复核 |

延迟需同请求的 Order 超时和 Payment 超过等待上限的记录，或可关联的服务端 Span。不可用需 Order 连接失败及同窗 Payment up 至少一个值为 0 的样本，空序列不能当成零。池等待需双端错误匹配，不能据此认定连接泄漏。正常需订单及支付成功的正向证据。

在复制出的两份知识标签中，将建议的 chunk_ids 对回同题 hits 的原文，逐条填写 supported_by_source。另填整题 correct 和 reason，检查遗漏条件或把可能性写成必然的情况。回答、证据、题目与标准答案保持原样。若回查原始响应后修订判断，保留初评，并区分原始响应和模型可见内容。

## 7. 独立评分与复算

完成标注再执行。已有终评需要复算时，第 1 节初始化后可直接用下面命令，评分目录会增加新文件，原清单保持不变。只读核验可使用第 1 节。

```powershell
& $py -m evaluation.score grade "$review/real"
if ($LASTEXITCODE -ne 0) { throw '真实窗口评分失败' }
& $py -m evaluation.score grade "$review/replay"
if ($LASTEXITCODE -ne 0) { throw '回放评分失败' }
$dev = 'artifacts/evaluation/week07/ask-20261215T122034693828Z.json'
$hold = "artifacts/evaluation/knowledge/holdout-$batch.json"
$stamp = Get-Date -Format yyyyMMddHHmmss
& $py -m evaluation.rag_score grade $dev "$review/dev-$stamp.json" --review "$review/dev-labels.json"
if ($LASTEXITCODE -ne 0) { throw '历史知识题评分失败' }
& $py -m evaluation.rag_score grade $hold "$review/hold-$stamp.json" --review "$review/hold-labels.json"
if ($LASTEXITCODE -ne 0) { throw '保留知识题评分失败' }
```

[score.py](score.py) 重读归档和标准答案，核对导出指纹，再用匿名 ID 合并标签并输出 scores-*.json。[rag_score.py](rag_score.py) 按报告哈希、题目和建议顺序检查标签。若不一致，保留旧结果并检查版本。每次 export 都会生成新的匿名编号，旧标签不能直接套到新导出包。

## 8. 解读指标，追查失败，写结论

| 问题 | 判读方式 |
|---|---|
| 调查完成了吗 | 查 status 和 stop_reason。validated 仅代表程序校验通过 |
| 主因是否匹配 | 在真实故障计划中，统计明确给出主因且家族匹配的次数。失败留在分母 |
| 严格通过了吗 | 运行完成、结论类型和家族匹配、覆盖充分、引用完整、摘要和逐条支持均满足。缺跑或待复核先标待定 |
| 给出结论是否可靠 | coverage 看明确给出根因的比例，selective_accuracy 只在这些诊断里看严格正确率 |
| 同窗表现是否稳定 | paired 按同窗同轮比较胜负与同过同败。pass_at_3 和 pass_all_3 分别看三轮至少一次和全部通过 |
| 是否承受工具故障 | 查 replay_fault 是否实际触发。f04 单列 controlled_failure 并读摘要，未触发单列 |
| 成本能否比较 | 分方法看工具失败/尝试、耗时中位数、模型调用、已知 Token 和缺失轮次。区分单次模型请求超时与调查整体超时 |

**复盘示例**。在逐轮索引找到 cf03 的 Single，打开[报告](../artifacts/investigations/inv_8533c55fd3894281bc61a0d7a2cd8078/report.json)第一条假设。按引用查 [evidence.json](../artifacts/investigations/inv_8533c55fd3894281bc61a0d7a2cd8078/evidence.json) 的 raw_ref。[Order 原文](../artifacts/investigations/inv_8533c55fd3894281bc61a0d7a2cd8078/raw/ev_adb2b678f04eea8672d78e55.json)显示 r1 超时并返回 504，[Payment 原文](../artifacts/investigations/inv_8533c55fd3894281bc61a0d7a2cd8078/raw/ev_2db475d6ec5f073d7a01a4c8.json)显示 r2 耗时 4020 ms。[轨迹](../artifacts/investigations/inv_8533c55fd3894281bc61a0d7a2cd8078/events.jsonl)显示两次日志查询均取得观测，Trace 搜索为空。报告已写明请求编号不同，仍将 r2 的延迟归因到 r1，属于推理中的错误关联。

最后对账计划数、排除项、失败、缺测、未复核和用量缺口。把逐轮编号、判定、理由和相对路径整理成索引，保存正式标签及分数的文件名和 SHA-256。按真实开发、保留、正常、合成、知识与恢复分别记录。脚本生成结构化结果，逐案解释、评审修订和最终 Markdown 由评审者另行撰写。第 8 周阶段 E 另负责版本交付与演示。
