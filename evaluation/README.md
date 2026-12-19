# AgentOps 评测

## 按案例、方法和轮次复测

在项目根目录执行以下命令可预览第 01 项的两次调查。加上 `--execute` 后会使用原来的实验流程，在本地主栈重新生成 c03 故障窗口和 c07 正常窗口，实际调用模型。

```powershell
.\venv\Scripts\python.exe -X utf8 -m evaluation.run_suite --baseline w820261216205143 --select c03:single:2 --select c07:single:1
```

- 每个 `--select 案例:方法:轮次` 只选一条，方法支持 `rule`、`single`、`multi`。轮次沿用原计划编号，选第 2 轮会直接运行一次，不执行第 1 轮。合成案例仍使用原回放后端。
- `--baseline` 读取历史批次并核对模型和预算。第 02 项后所有方法最多尝试 7 次工具，Single 和 Multi 各有 3 次模型采证、1 次报告，Rule 不调用模型。旧 5/2 计划及仅 Single 调整过的计划只供历史对照，预览会标明预算变化，`comparison.json` 保存两侧的 `limits`。新窗口的请求和时间戳会变化，轮次编号不保证模型输出或流量相同。
- 新实验省略 `--batch`。用 `--batch 新批次名 --execute` 续跑会自动恢复选测范围，保留已归档的成功和失败记录。省略所有筛选参数新建批次时仍执行完整套件。
- 查看 `artifacts/evaluation/<新批次>/comparison.json` 中的前后结论、耗时、Token 和调查编号。通过 `suite.json` 查找窗口，按 `artifacts/investigations/<调查编号>/report.md` 查看报告。严格通过和陈述支持度需按原流程复核，评分只统计选中的行。

从 [Evaluation 全流程指南](evaluation_process.md) 开始。复核第 8 周实验可直接阅读 [独立评分与最终结论](week08/results.md) 和 [受控恢复记录](week08/recovery.md)。

可复用的评测模块和案例直接放在本目录。按周保留基线、依赖快照和脱敏总结，运行产物留在项目根目录的 `artifacts/evaluation/`。旧版 week03、week07 题集与历史脚本沿用原路径。

## 可用的重启回归

在项目根目录使用一个 PowerShell，保持 8010 和 5173 空闲。需要现有 venv、console 依赖、Chrome、Playwright 和已完成的 API 调查。无需 Docker、Ollama 和 GLM。

```powershell
$env:PYTHONUTF8 = '1'
.\venv\Scripts\python.exe -m evaluation.check_restart
```

[启动脚本](check_restart.py) 在临时副本启动 API 和 Vite，并调用 [Chrome 检查](check_history.cjs)。预期两次输出相同调查和证据编号，退出码 0。详见 [第 8 周基线](week08/README.md)。

## 故障评测开发约定

准备入口见 [B2 教程](../docs/agent/B2_故障案例与窗口准备.md)，三方法对照见 [阶段 C 教程](../docs/agent/C_规则基线与等预算对照.md)，独立评分见 [阶段 D 教程](../docs/agent/D_独立评分与效果分析.md)。

| 阶段 | 文件 | 数据边界 |
| --- | --- | --- |
| 准备 | `cases.json`、`prepare.py` | 实验人员使用。记录实际复现、恢复和遥测情况 |
| 调查 | `baseline.py`、`evaluate.py` | 调度端核对实验记录，调查方法只接收干净的事件、预算和受控的工具权限 |
| 评分 | `expected.json`、`score.py` | 调查结束后结合实验记录和归档独立判定 |
| 汇总 | `metrics.py` | 统计分母、配对结果、稳定性和鲁棒性 |
| 知识评测 | `questions.json`、`rag_score.py` | 新题和历史题分开，独立保存人工标注 |

新运行目录为 `artifacts/evaluation/<批次>/<案例编号>/`。目录名、操作记录和标准答案均不进入提示词。文件分离只定义数据流，不能替代操作系统权限隔离。

## 阶段 C 验收

阶段 C 只开发并离线验证接口。第 8 周已在阶段 D 完成正式采集和评分，后续实验使用独立批次。

[固定证据回放教程](../docs/agent/C4_固定证据回放与鲁棒性.md) 说明如何编写 `evaluation/replay.py` 和 `evaluation/robustness.py`。配套 [接口测试](test_replay.py) 只使用临时目录和进程内 MCP。合成结果与真实窗口分开归档，c08/f03 和 cf01/p0 分别共享一份记录。

- [离线测试](test_evaluate.py) 使用临时归档和模拟工具。两个评测模块尚未创建时会跳过，不能计作通过。
- [运行说明](../docs/agent/C_规则基线与等预算对照.md#验收与运行边界) 先核对 B2 窗口的 ready 状态和遥测有效性。准备命令的 `--execute` 会注入实验故障。对照命令的 `--rule-only` 只读 MCP，`--execute` 会调用真实聊天模型。
- 验收要求同一窗口下三种方法各有独立调查编号、轨迹、证据和结果记录。单轮超时或失败仍保留，其他方法继续。报告 validated 仅说明程序校验通过，根因与证据支持度在阶段 D 复核。
