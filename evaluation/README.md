# AgentOps 评测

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
