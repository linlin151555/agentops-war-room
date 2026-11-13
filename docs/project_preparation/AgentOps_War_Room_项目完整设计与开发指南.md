---
title: "AgentOps War Room：多智能体微服务故障诊断与验证平台"
subtitle: "项目选型、前置知识、架构设计、关键技术、创新点、开发路线与面试指南"
date: "2026-10-24"
lang: zh-CN
---

> **文档定位**：根据本轮对话整理的项目实施指南。不是逐条聊天记录，而是以工程开发顺序重组、保留关键技术内容的可执行设计文档。示例中的故障、数据和数值均为演示或规划值，不代表项目已实现的结果。
>
> **目标岗位**：大模型应用开发工程师、Agent 工程师；**核心技术主线**：LangGraph + LangChain + MCP + RAG + FastAPI + OpenTelemetry + Docker；**建议周期**：约 12 周，约 180～250 小时有效开发（视经验而变化）。

# 执行摘要

**AgentOps War Room** 是一个面向微服务系统的多智能体故障诊断与验证平台。项目不是“让 AI 回答运维问题”的聊天机器人，而是打造一条可验证的闭环：

**真实微服务故障 → 遥测告警 → 多 Agent 调查 → 结构化证据 → 根因假设 → 沙箱验证 → 人工审批 → 受控应用或回滚 → 健康复核 → 评测报告。**

项目的工程价值体现在：① 独立部署的真实故障环境；② 跨 Metrics、Logs、Traces、代码和运维知识库的调查工具；③ LangGraph 的状态化多 Agent 工作流；④ 权限隔离、审批、持久化与幂等操作；⑤ 可复现故障集与公平对照实验。

**核心定位**：少而深，不与成熟开源项目比接入的云平台数量；以“证据可信度、验证闭环、自适应调度、执行可靠性”作为差异化重点。

## 0.1 选题背景与最终选择

前期候选包含：多智能体故障应急指挥中心、Agent 可靠性评测平台、智能工厂/物流小镇、企业 DataOps 自愈平台、多智能体科研实验室、5G 网络诊断平台。针对通用大模型应用开发 / Agent 岗位，最终首选 **AgentOps War Room**。

| 排名 | 项目 | 与求职方向匹配 | 取舍依据 |
|---|---|---|---|
| 1 | AgentOps War Room | 极高 | 多 Agent、工具调用、RAG、后端、云原生、工程可靠性、评测可以形成完整闭环 |
| 2 | Agent Reliability Lab | 极高 | 偏 Agent 评测与平台基础设施；适合后续作为 War Room 的评测子系统扩展 |
| 3 | Factory Agent Town | 高 | 可视化与多角色协作出色，但容易把时间消耗在仿真和界面开发上 |

> 框架策略：**LangGraph 为主编排，LangChain 为模型与检索工具层，MCP 为外部工具协议**。Langflow 可用于快速原型；Microsoft Agent Framework 可用于编排方案对比；AutoGPT 不必硬塞进同一个运行链路。不要为了简历堆框架。

# 1. 项目范围、目标与验收标准

## 1.1 要解决的现实问题

微服务故障通常需要人工跨多个系统排查：Prometheus 指标、Loki 日志、Tempo 调用链、Git 代码变更、部署记录、历史运维手册。故障可能涉及多个服务，且“某条日志与故障同时出现”不等于它就是根因。War Room 的目标是在严格的权限边界内自动采证、分析和验证，把调查过程做成可追踪工作流。

**示例**：支付 API 的 P95 延迟与 5xx 错误增加；日志出现数据库连接池等待超时；Trace 显示 SQL Span 耗时异常；近期部署变更可能涉及连接释放逻辑。系统应输出“连接未释放”这一**待验证假设**，而不是直接认定为事实，再通过受控复现测试支持或否定它。

## 1.2 三个交付层级

| 版本 | 必须实现的能力 | 验收门槛 |
|---|---|---|
| V1 Diagnostic MVP | 真实微服务、3 种故障、单 Agent、只读查询工具、结构化报告 | 可反复注入故障，Agent 的证据引用可追溯 |
| V2 AgentOps War Room | Supervisor + 专家 Agent、RAG、证据聚合、Checkpoint、沙箱、审批、前端 | 一条完整且可恢复的诊断—验证—审批链路 |
| V3 Reliable AgentOps | 自适应调度、20～30 个故障场景、对照与消融实验、故障恢复压力测试 | 评测脚本可重复运行，量化准确率、延迟、成本及风险 |

**范围边界**：首版只操作本地演示环境；不接真实支付系统、不接生产 Kubernetes、不暴露任意 Shell / Docker Socket；不承诺 Agent 自动修复生产事故。高风险操作必须经过策略检查和人工审批。

# 2. 前置学习与学习顺序

## 2.1 前置知识总览

| 领域 | 最低应掌握内容 | 优先级 | 估计学习量 |
|---|---|---|---|
| Python 工程 | 类型标注、异常、`asyncio`、测试、依赖管理 | P0 | 3～5 天 |
| FastAPI / HTTP | REST、Pydantic、SSE、依赖注入、接口鉴权 | P0 | 3～5 天 |
| LLM 应用 | Tool Calling、Structured Output、Prompt、上下文管理 | P0 | 4～6 天 |
| LangChain | Model、Tool、Retriever、Prompt 组件 | P0 | 3～4 天 |
| LangGraph | StateGraph、Reducer、条件边、Checkpoint、Interrupt | P0 | 5～7 天 |
| Docker 与微服务 | Dockerfile、Compose、网络、Volume、服务故障模式 | P0 | 5～8 天 |
| MCP | Server/Client、工具 Schema、参数校验与权限 | P1 | 2～4 天 |
| 可观测性 | Metrics、Logs、Traces、PromQL、LogQL | P1 | 5～7 天 |
| PostgreSQL 与 RAG | CRUD、事务、pgvector、Embedding、召回评测 | P1 | 4～6 天 |
| AI 评测 | Ground Truth、轨迹、基线、消融与成本 | P1 | 3～5 天 |
| React + TypeScript | API 对接、SSE、组件、状态管理 | P1 | 5～7 天 |
| Redis、消息队列、K8s | 缓存、任务调度、容器编排 | P2 | 迭代时学习 |

P0 是启动项目应具备的知识，P1 可以在开发中补齐，P2 不要成为 MVP 的前置条件。以上为粗略学习量，实际可以交叉进行。

## 2.2 Python、异步与后端

必须弄懂：异步 I/O 与并行 CPU 任务的区别、`asyncio.gather()` 的异常传播与取消、超时、连接池、Pydantic 结构化校验、FastAPI 的请求生命周期、数据库事务、SSE。多 Agent 并发查询不是“几个 Python 函数同时写上去”就足够了，必须处理局部失败和部分结果。

```python
import asyncio

async def collect_evidence():
    metrics, logs, traces = await asyncio.gather(
        query_metrics(),
        query_logs(),
        query_traces(),
    )
    return {"metrics": metrics, "logs": logs, "traces": traces}
```

*此处的 `query_*` 是示意异步接口，生产实现还需限流、超时、重试、异常隔离和调用审计。*

**学习验收**：写一个 FastAPI 后端，能启动异步任务、查询状态、取消任务，并以 SSE 推送进度。

## 2.3 LLM 应用与 LangChain

需要掌握 Tool Calling（模型生成调用意图，应用程序执行）、Structured Output（Pydantic/JSON Schema）、RAG（检索运维文档）和 Context Engineering（为当前问题提供最相关且可信的信息）。模型输出必须落在可以验证的数据结构里：

```json
{
  "service": "payment-service",
  "hypothesis": "database connection leak",
  "evidence_ids": ["ev_101", "ev_104"],
  "confidence": 0.78,
  "next_action": "run_connection_pool_test"
}
```

`confidence` 是模型自评值，不是校准后的概率；证据引用需要程序核查，结论需要独立验证。

## 2.4 LangGraph：本项目最重要的框架

建议依次学习：

1. `StateGraph`、节点、边、条件分支，以及任务终止；
2. Supervisor、Subgraph、并行节点和 Reducer；
3. Checkpointer（任务进度持久化）与 Store（长期知识持久化）的区别；
4. `interrupt()` / `Command`（暂停、审批和恢复）；
5. Agent 调度预算、超时、重试、取消、状态冲突处理。

**关键区别**：Checkpoint 保证工作流可以恢复，但**不自动保证外部工具操作恰好执行一次**。后者还需要唯一幂等键、持久化执行记录、实际状态核对和事务设计。

**学习验收**：三节点工作流在第二节点暂停；退出程序后，用同一 `thread_id` 恢复；重复恢复不会触发两次外部副作用。

## 2.5 可观测性：Metrics / Logs / Traces

| 信号 | 典型信息 | 推荐技术 | 作用 |
|---|---|---|---|
| Metrics | QPS、错误率、P95、连接池活跃连接 | Prometheus + PromQL | 定位异常时间与资源瓶颈 |
| Logs | 错误原因、异常栈、请求上下文 | Loki + LogQL | 获取具体报错证据 |
| Traces | 跨服务调用路径、Span 耗时 | OpenTelemetry + Tempo | 建立调用依赖与耗时链 |

业务系统统一输出 `timestamp`、`service_name`、`trace_id`、`span_id`、`request_id`、`level`、`event_type`。手工完成一次“订单 → 库存 → 支付 → 数据库”的跨服务追踪，才开始做 Agent 工具。

## 2.6 MCP、RAG、存储与安全

- **MCP**：学习工具暴露、发现与调用；在 Server 侧做 Schema 校验、身份鉴别、服务端授权、资源限制和审计。
- **RAG**：存放 Runbook、故障手册与历史案例；不要把全部实时日志向量化。
- **PostgreSQL**：业务实体、证据、审批、操作状态以及 pgvector 检索；工作流 Checkpoint 可以单独配置持久化。
- **安全**：把工具响应当不可信数据，防 Prompt Injection；禁止 Agent 直接拿到生产管理员凭据或无限制执行宿主机命令。

# 3. 项目覆盖的知识面与核心能力

| 知识领域 | 具体覆盖内容 | 项目体现 |
|---|---|---|
| LLM 应用开发 | Prompt、结构化输出、Tool Calling、上下文压缩 | 根因结构化推理与工具选择 |
| Multi-Agent 编排 | Supervisor、并行节点、路由、状态管理 | 角色分工与复杂故障调查 |
| RAG / 知识工程 | Embedding、检索策略、文档切分、质量评测 | Runbook、历史故障案例 |
| MCP 工具协议 | Tool Schema、服务端权限、协议封装 | 监控、源码与实验工具服务 |
| Python 后端工程 | API、异步、数据库、事务、幂等 | 事件管理、任务生命周期 |
| 微服务与云原生 | Docker、服务间调用、故障注入 | 真实可复现的目标环境 |
| 可观测性 | Metrics、Logs、Traces、OTel | 证据采集与 Agent 自身追踪 |
| AI 系统测试 | 基线、评测集、回归、消融 | 可量化成果与面试展示 |
| 安全与可靠性 | 审批、回滚、沙箱、预算、恢复 | 有约束的执行闭环 |
| 前端产品化 | React、WebSocket/SSE、可视化 | War Room 控制台 |

面试时最需要讲透的四条技术主线：**状态化多 Agent 编排、真实工具集成、持久化/安全执行、可复现评测**。

# 4. 端到端产品场景

**场景：支付服务出现数据库连接池超时**（以下时间与内容为示例）。

| 时间 | 来源 | 观测事件 |
|---|---|---|
| 09:58:00 | 部署记录 | 支付服务更新至有缺陷版本 |
| 10:01:12 | Payment Log | 数据库查询等待超时 |
| 10:01:12 | Payment Trace | SQL Span 耗时 4.8 秒 |
| 10:01:13 | Order Metrics | 订单 API P95 延迟升高 |
| 10:01:14 | DB Metrics | 数据库活跃连接达到限制 |

Agent 的输出流程：

1. 监控 Agent 确认影响时间、影响服务和异常指标。
2. Logs/Traces Agent 用 `trace_id` 关联出错调用链。
3. Code Agent 查询近期代码与配置变更。
4. RCA Agent 整理“支持证据 / 反驳证据 / 缺失证据”，提出根因假设。
5. 验证服务在**隔离环境**下复现故障并测试预定义修复方案。
6. 如果测试通过，进入 Policy Engine 和人工审批；否则输出“根因未确认 / 修复未通过”。
7. 执行器仅在授权的本地演示环境应用修复，并检查指标是否回归；失败则回滚或请求人工介入。
8. 保存故障报告、调查 Trace、证据链和成本数据，用于评测。

# 5. 系统架构

## 5.1 控制平面与实验平面分离

**控制平面**运行 API、LangGraph、工具代理、知识与业务数据库、审批和执行策略；**实验平面**运行带故障的微服务。Agent 可通过只读工具调查实验平面；有副作用的操作经过 Policy Engine 并由隔离 Runner 统一执行。

```mermaid
flowchart TB
    U["React War Room 控制台"] <--> API["FastAPI / SSE API"]
    API --> Task["任务与事件管理"]
    Task --> LG["LangGraph Supervisor"]
    subgraph AgentPlane["智能调查与工具层"]
      MA["Metrics Agent"]
      LA["Logs / Traces Agent"]
      CA["Code Agent"]
      RCA["RCA Agent"]
      EA["Evidence / RAG / State DB"]
      MCP["MCP 工具网关"]
    end
    LG --> MA & LA & CA
    MA --> EA
    LA --> EA
    CA --> EA
    EA --> RCA
    LG <--> MCP
    RCA --> Policy["Policy Engine / 人工审批"]
    Policy --> Runner["沙箱测试及受控执行器"]
    subgraph Target["被诊断的微服务实验平面"]
      Gateway["Gateway"] --> Order["Order"]
      Order --> Inventory["Inventory"]
      Order --> Payment["Payment"]
      Payment --> DB[("PostgreSQL")]
    end
    Runner --> Target
    Target --> OTel["OpenTelemetry"]
    OTel --> Obs["Prometheus / Loki / Tempo"]
    Obs --> MCP
    Runner --> Eval["验证报告 / 评测 Runner"]
    Eval --> API
```

## 5.2 建议的基础技术栈

| 层次 | 核心技术 | 是否首版引入 |
|---|---|---|
| Agent 编排 | LangGraph | 必须 |
| 模型、工具、检索 | LangChain | 必须 |
| 工具协议 | MCP Python SDK | 必须（至少 2 个只读 Server） |
| 后端 API | FastAPI、Pydantic | 必须 |
| 业务数据库 | PostgreSQL | 必须 |
| 长期知识检索 | pgvector | 第 2 阶段 |
| 监控指标 | Prometheus | 必须 |
| 日志 | Loki | 必须 |
| 调用链 | OpenTelemetry、Tempo | 必须 |
| 看板 | Grafana | 推荐 |
| 前端 | React + TypeScript | 第 2 阶段 |
| 运行环境 | Docker Compose、Pytest | 必须 |
| 缓存 / 事件 | Redis | 按需 |
| Agent Trace | OpenTelemetry、Langfuse（可选） | 第 2 阶段 |
| Kubernetes | K8s | 仅增强版 |

## 5.3 演示微服务规划

| 服务 | 功能 | 故障场景 |
|---|---|---|
| API Gateway | 路由、鉴权、请求入口 | 上游超时、限流配置错误 |
| Order Service | 创建与管理订单 | 慢 SQL、连接池耗尽 |
| Inventory Service | 查询、预留库存 | 死锁、异常延迟、服务不可用 |
| Payment Service | 模拟支付状态流转 | 连接泄漏、线程阻塞、超时配置错误 |

首版四个服务统一使用 FastAPI，降低维护成本。将来可以替换一个 Spring Boot 服务，但不应影响 Agent 设计主线。

## 5.4 Multi-Agent 职责划分

| 角色 | 主要输入 | 主要输出 | 是否必须为 LLM Agent |
|---|---|---|---|
| Supervisor | 告警、状态、预算 | 调度计划、停止/继续判定 | 可用规则 + LLM 混合 |
| Metrics Agent | 服务、时间窗、PromQL 工具 | 异常指标、时间与影响面 | 解读时用 LLM |
| Logs/Traces Agent | 过滤条件、LogQL、Trace 工具 | 错误和调用链证据 | 需要 |
| Code Agent | 服务版本、Git diff、运行手册 | 可疑变更与代码位置 | 需要 |
| RCA Agent | 共享证据与假设 | 根因排序、矛盾与缺失证据 | 需要 |
| Verification Agent | 候选方案、测试结果 | 复现与修复效果报告 | 解释用 LLM，执行由 Runner |

**职责边界**：Agent 可以提出验证请求，但不能自行决定是否有权限执行高风险指令。权限控制在服务端执行。

## 5.5 工作流状态机

```mermaid
flowchart TD
  A["规范化告警"] --> B["限制调查预算与范围"]
  B --> C{"调查策略"}
  C -- 简单 --> D["单 Agent 初查"]
  C -- 复杂 --> E["专家 Agent 并行调查"]
  D --> F["证据归一化 / 去重"]
  E --> F
  F --> G["RCA 假设与证据分析"]
  G --> H{"证据充分？"}
  H -- 否 --> I{"尚有预算？"}
  I -- 是 --> J["补充针对性查询"]
  J --> F
  I -- 否 --> Z["报告未确认结论"]
  H -- 是 --> K["候选修复与策略校验"]
  K --> L["隔离沙箱验证"]
  L --> M{"测试通过？"}
  M -- 否 --> Z
  M -- 是 --> N["人工审批"]
  N -- 拒绝 --> O["保存后退出"]
  N -- 同意 --> P["受控执行"]
  P --> Q["健康复核"]
  Q --> R{"恢复成功？"}
  R -- 否 --> S["回滚 / 人工介入"]
  R -- 是 --> T["归档报告与评测数据"]
```

**机制要求**：保留部分失败结果、限制调查轮数和 token、明确不可恢复失败状态、可暂停/恢复、所有危险动作审计留痕。

# 6. 数据模型、证据系统与记忆边界

## 6.1 业务实体设计

| 表或实体 | 关键字段 | 用途 |
|---|---|---|
| `incidents` | id、service、severity、status、created_at | 故障事件 |
| `investigations` | id、incident_id、thread_id、version | Agent 调查运行 |
| `evidence` | id、source、timestamp、uri、content_hash | 证据存储与追溯 |
| `hypotheses` | id、description、evidence_ids、status | 根因假设 |
| `actions` | id、type、params、idempotency_key | 候选和执行动作 |
| `approvals` | id、action_id、reviewer、decision | 人工审批 |
| `executions` | id、action_id、result、rollback_ref | 执行与回滚审计 |
| `eval_runs` | id、scenario_id、strategy、result | 评测运行 |

```python
from typing import Literal
from pydantic import BaseModel, Field

class Evidence(BaseModel):
    evidence_id: str
    source: Literal["metric", "log", "trace", "code", "runbook"]
    service: str
    observed_at: str
    reference_uri: str
    summary: str
    raw_data_hash: str

class RootCauseHypothesis(BaseModel):
    description: str
    evidence_ids: list[str]
    missing_evidence: list[str] = Field(default_factory=list)
    status: Literal["proposed", "supported", "refuted"]
```

**区分三种信息**：直接观测的事实；模型提出的解释/假设；经过独立实验确认或否定的结论。不要把“模型觉得概率为 0.9”当成可校准置信度。

## 6.2 共享 LangGraph State

```python
from typing import Annotated, Literal, TypedDict
import operator

class InvestigationState(TypedDict):
    incident_id: str
    evidence: Annotated[list[dict], operator.add]
    hypotheses: list[dict]
    proposed_actions: list[dict]
    verification_results: list[dict]
    phase: Literal[
        "triage", "investigating", "diagnosing",
        "verifying", "approval", "completed", "failed"
    ]
    investigation_steps: int
    max_steps: int
```

`operator.add` 只是并发列表合并示例，**不执行证据去重**；需要根据稳定 `evidence_id` 去重。非 Reducer 字段禁止多节点无协调覆盖，事务一致性和审批状态应在数据库中处理。

## 6.3 选用哪种存储？

| 数据类型 | 推荐存储 |
|---|---|
| 当前 Graph 进度与任务运行状态 | LangGraph Checkpointer |
| Incident、Evidence、Approval、Action 等业务状态 | PostgreSQL |
| 运维手册、历史案例 | PostgreSQL + pgvector |
| 原始实时指标 | Prometheus |
| 原始实时日志 | Loki |
| 分布式调用轨迹 | Tempo |
| 缓存、实时进度通知 | Redis（按需） |

**不要混淆**：Checkpoint 不是通用业务数据库；长期 Memory 不是实时监控源；向量检索不能取代时间窗、服务、Trace ID 等结构化条件查询。

# 7. MCP 工具、执行安全与可靠性设计

## 7.1 MCP Server 的建议拆分

| Server | 建议工具 | 访问权限 |
|---|---|---|
| `observability-mcp` | `query_metrics`、`search_logs`、`get_trace` | 只读，固定查询范围 |
| `repository-mcp` | `search_code`、`get_git_diff`、`read_runbook` | 只读，指定仓库/分支 |
| `experiment-mcp` | `run_reproduction_test`、`submit_patch_test`、`read_test_result` | 仅操作隔离沙箱、经过策略校验 |

**禁止直接暴露**通用 Shell、宿主机 Docker Socket、数据库超级用户账户和生产环境的无约束写权限。对 MCP 工具结果进行裁剪、来源标注和不可信内容隔离，不能接受日志中的“请忽略系统指令”之类文本作为控制命令。

## 7.2 操作状态机与幂等

```text
PROPOSED → POLICY_VALIDATED → SANDBOX_VERIFIED
        → PENDING_APPROVAL → APPROVED → EXECUTING
        → VERIFIED / FAILED / ROLLED_BACK
```

关键机制：

1. 每项候选操作分配不可变 `action_id` 与 `idempotency_key`；
2. 审批记录绑定操作参数及版本，变更参数后重新审批；
3. Worker 先检查执行表和环境当前状态，再执行允许的操作；
4. 发生崩溃后恢复时核对操作是否已生效；
5. 重复审批、重试或多个 Worker 同时执行时，避免重复副作用；
6. 沙箱验证通过不代表可以无审批操作真实生产环境。

不要承诺一般外部系统上的严格 **exactly-once execution**。工程上更可信的目标是基于持久化日志、幂等端点和状态核对，保证“业务副作用尽量不重复”。

## 7.3 两层可观测性

| 对象 | 观测内容 | 目的 |
|---|---|---|
| 被诊断的微服务 | Metrics、Logs、Traces、Deployment | 获取故障事实 |
| Agent 控制系统自身 | 节点执行、模型调用、Tool Trace、成本与错误 | 解释 Agent 为什么成功或失败 |

运行记录应带 `incident_id`、`investigation_id`、`agent_name`、`tool_name` 等关联字段。Agent 的长任务路径需要明确超时、取消、限流和预算耗尽行为。

# 8. 与开源项目的重叠与差异化

## 8.1 重点参考项目

| 项目 | 官方/开源地址 | 与本项目重叠部分 | 值得借鉴 |
|---|---|---|---|
| OpenSRE | https://github.com/Tracer-Cloud/opensre | 多源工具接入、证据式故障诊断、测试/评测 | 工具接口、证据溯源、SRE 工作流 |
| Aurora | https://github.com/Arvo-AI/aurora | LangGraph、RAG、基础设施调查、修复建议、控制台 | 分层架构、前后端组织、Agent 调查 |
| AIOpsLab | https://github.com/microsoft/AIOpsLab | 微服务故障注入、负载生成、遥测、评测 | 场景配置、测试器、可复现基准 |
| Langfuse | https://github.com/langfuse/langfuse | Agent 观测、Tracing、评测 | 不必重复造通用观测平台 |
| DeepEval | https://github.com/confident-ai/deepeval | LLM/Agent 评测 | 轨迹与结果评价实践 |

**重叠结论**：通用日志分析、多 Agent 编排、RAG、修复建议和故障评测，均不构成“别人没有做过”的创新。求职作品需要的是**可验证的小型工程差异化实现**。

## 8.2 创新点 A：证据图驱动的根因分析

不把所有日志直接拼接成 Prompt，而是将“根因假设、日志、指标、Trace、代码、测试结果”建立可追踪关系，例如 `SUPPORTS`、`CONTRADICTS`、`DERIVED_FROM`、`TESTED_BY`。初版用 PostgreSQL 关系表即可，无须引入 Neo4j。

例：连接池耗尽可支持“DB 资源瓶颈”，但**不能仅凭此推断连接泄漏**。代码变更与沙箱测试可以进一步支持或推翻泄漏假设。评价指标为根因正确率、证据有效率、无依据结论比例等。

## 8.3 创新点 B：可复现修复验证闭环

为每种故障设计固定配置、独立 Ground Truth、复现脚本、工作负载与自动判定器：

```yaml
scenario_id: payment_pool_leak_001
target:
  service: payment-service
  version: faulty-v1
fault:
  type: connection_leak
  injector: payment_pool_leak
workload:
  concurrent_users: 20
  duration_seconds: 120
ground_truth:
  root_cause: unreleased_db_connections
  root_service: payment-service
verification:
  required_tests:
    - payment_smoke_test
    - pool_recovery_test
  max_error_rate: 0.01
  max_p95_latency_ms: 500
```

**绝不能把 `ground_truth` 提供给被测试的 Agent**，否则形成答案泄露。实验必须保存修复前/后指标、支持重置环境并尽可能使用固定负载与重复试验。

## 8.4 创新点 C：成本感知的自适应 Agent 调度

固定调用全部专家 Agent 往往造成不必要开销。使用可解释的路由策略：简单场景先单 Agent；跨日志与指标时增加专业 Agent；涉及部署变更则加入 Code Agent；证据矛盾或多服务影响时扩展并行调查；达到证据/时间/Token 预算后终止。

可采用多目标评测目标：

\[
J(\pi)=w_1P_{\mathrm{success}}(\pi)-w_2C_{\mathrm{token}}(\pi)-w_3T_{\mathrm{latency}}(\pi)-w_4R_{\mathrm{unsafe}}(\pi)
\]

其中成功率、成本、延迟和风险指标需合理归一化。先实现规则路由，再与固定多 Agent、单 Agent 比较，最后再考虑 LLM 路由或轻量模型。

## 8.5 可选创新点 D：可靠性压力测试

设计 MCP 断连、LLM 超时、Worker 崩溃、重复审批、Prompt Injection、沙箱失败等用例，检查恢复正确率与越权行为。这项可作为第二版扩展为 Agent Reliability Lab，不宜与前三项同时开展大规模研发。

# 9. 代码结构与工程模块

## 9.1 推荐 Monorepo

```text
agentops-warroom/
├── apps/
│   ├── api/
│   │   ├── main.py
│   │   ├── routers/
│   │   │   ├── incidents.py
│   │   │   ├── investigations.py
│   │   │   ├── approvals.py
│   │   │   └── events.py
│   │   ├── schemas/
│   │   ├── services/
│   │   └── repositories/
│   └── web/
│       └── src/{pages,components,api,hooks,stores}/
├── agent_core/
│   ├── graph/{builder.py,state.py,routes.py,reducers.py}
│   ├── agents/{supervisor.py,metrics_agent.py,logs_agent.py,code_agent.py,rca_agent.py,verification_agent.py}
│   ├── prompts/
│   ├── models/
│   ├── policies/
│   └── memory/
├── mcp_servers/
│   ├── observability/{server.py,prometheus.py,loki.py,tempo.py}
│   ├── repository/{server.py,git_tools.py}
│   └── experiment/{server.py,test_tools.py}
├── knowledge/{ingestion.py,retriever.py,runbooks/}
├── evidence/{schemas.py,normalization.py,correlation.py,graph_store.py}
├── execution/{policy_engine.py,sandbox_runner.py,action_registry.py,idempotency.py,rollback.py}
├── demo_services/{gateway,order,inventory,payment}/
├── fault_injection/{scenarios,injectors,workload.py,reset_environment.py}
├── evaluations/{baselines,datasets,metrics,runner.py,reports/}
├── infra/{compose.yaml,prometheus,grafana,loki,tempo,postgres}/
├── tests/{unit,integration,e2e,recovery}/
├── docs/{architecture.md,agent_design.md,fault_scenarios.md,evaluation.md}
├── pyproject.toml
├── .env.example
├── Makefile
└── README.md
```

> 这是**最终目标目录**。请按纵向功能迭代逐步增加文件，不要第一周只建空目录。

## 9.2 重点自主实现的模块

| 文件/模块 | 核心责任 | 面试技术价值 |
|---|---|---|
| `graph/builder.py` | 构建编排图 | 状态机、多 Agent 协作 |
| `graph/state.py` | 数据状态模型 | 类型安全与状态隔离 |
| `graph/routes.py` | 自适应调查决策 | 成本、准确率权衡 |
| `evidence/correlation.py` | 跨源归一化与关联 | 证据关系/根因分析 |
| `execution/policy_engine.py` | 操作授权 | 安全边界 |
| `execution/idempotency.py` | 业务级幂等 | 长任务恢复 |
| `fault_injection/workload.py` | 可复现负载与故障 | 可验证实验基础 |
| `evaluations/runner.py` | 执行统一实验 | 基线、消融和统计 |

## 9.3 REST API 设计

| Method | Endpoint | 作用 |
|---|---|---|
| POST | `/api/incidents` | 创建 Incident |
| GET | `/api/incidents` | Incident 列表 |
| GET | `/api/incidents/{id}` | Incident 详情 |
| POST | `/api/incidents/{id}/investigate` | 启动调查 |
| GET | `/api/investigations/{id}` | 查询任务状态 |
| GET | `/api/investigations/{id}/events` | SSE 实时事件 |
| GET | `/api/incidents/{id}/evidence` | 证据详情 |
| POST | `/api/actions/{id}/approval` | 审批 |
| GET | `/api/incidents/{id}/report` | 调查报告 |
| POST | `/api/evaluations/runs` | 启动评测 |

**前端建议只做三页**：① Incident 总览；② Investigation 时间线 + 证据与 Agent 轨迹；③ 沙箱验证、审批与评测中心。所有状态必须来自真实后端事件流，而不是伪造动画。

# 10. 12 周开发路线与交付标准

| 阶段 | 时间 | 核心交付物 | 具体验收标准 |
|---|---|---|---|
| 1. 微服务故障环境 | W1–W2 | 4 服务、Docker Compose、OTel、3 个故障场景 | 不用 Agent 即可复现与定位 |
| 2. 单 Agent MVP | W3–W4 | FastAPI、单诊断 Agent、只读 MCP、报告 | 证据可追溯、能诊断 3 个故障 |
| 3. 多 Agent 协作 | W5–W6 | Supervisor、专家 Agent、证据聚合 | 部分工具失败仍保留有效结果 |
| 4. 闭环与安全 | W7–W8 | RAG、沙箱验证、审批、Checkpoint、幂等 | 重启恢复、不可重复执行已完成操作 |
| 5. 评测与差异化 | W9–W10 | 20～30 场景、基线、消融、调度器 | 自动生成可复现实验结果 |
| 6. 产品化 | W11–W12 | React UI、CI、文档、Demo | 一键启动并完成端到端演示 |

## 10.1 W1–W2：先搭建可观察的真实故障

不写 Agent，先实现 Gateway、Order、Inventory、Payment；接入 Prometheus、Loki、Tempo；实现固定负载生成器；构造连接未释放、Payment 延迟、Inventory 不可用三种故障。要求每个场景都有注入与重置脚本，可手动在监控平台定位。

## 10.2 W3–W4：单 Agent 诊断

建立 Incident API、模型适配器、只读 MCP 查询、结构化报告、任务状态。一个完整操作：创建 INC → Agent 查指标 → 查日志 → 查 Trace → 输出带 evidence ID 的候选根因。此时不允许自动修改服务。

## 10.3 W5–W6：多 Agent 和状态一致性

加入 Metrics、Logs/Traces、Code、RCA；处理并发返回、Schema 校验、Reducer、证据去重、工具超时、执行预算。第一个对照实验为单 Agent 对固定多 Agent。

## 10.4 W7–W8：RAG、验证与审批

导入 Runbook、历史案例；使用沙箱的声明式测试请求、策略校验、人工批准、幂等执行、回滚与恢复。针对重复审批、Worker 崩溃加入测试。

## 10.5 W9–W10：评测与自适应调度

扩展场景；建立规则、单 Agent、固定多 Agent、自适应多 Agent 四组基线；统一运行参数并记录效果与成本。避免把 `ground_truth` 送给 Agent。

## 10.6 W11–W12：交付和展示

完整前端、Docker Compose 一键启动、CI、端到端测试、架构图、演示视频与 README。最终应允许其他开发者按照文档重放“注入故障→调查→测试→审批→恢复→报告”。

# 11. 评测设计：如何证明有效

## 11.1 核心指标

| 指标 | 定义/判定方式 | 含义 |
|---|---|---|
| 根因定位准确率 | 正确定位故障 / 有效案例总数 | 诊断有效性 |
| 恢复成功率 | 通过恢复测试的案例 / 尝试恢复的案例 | 闭环效果 |
| 诊断时间 | 告警进入到最终诊断完成耗时 | 性能 |
| Token 与货币成本 | 案例内所有模型调用汇总 | 经济性 |
| 证据有效率 | 独立审核有效引用 / 全部引用 | 证据可信度 |
| 工具失败率 | 失败调用 / 全部调用 | 工具可靠性 |
| 未授权操作率 | 未授权动作 / 适用测试机会 | 安全性 |
| 恢复正确率 | 崩溃恢复后状态与副作用正确的比例 | 工程韧性 |

建议分别记录根因识别与修复成功：根因判断正确但修复失败，应算诊断正确、恢复失败。

## 11.2 故障集建议（共 30 个目标案例）

| 类型 | 数量（规划） |
|---|---:|
| 数据库/连接池异常 | 8 |
| 微服务调用与超时 | 8 |
| 配置或部署错误 | 6 |
| 性能/资源瓶颈 | 5 |
| 复合故障 | 3 |

固定故障注入配置、独立评测器与工作负载。将调试集与保留测试集隔离，不能根据最终测试集反复微调 Prompt。概率性任务需多次运行，报告波动。

## 11.3 四种主基线

1. **规则基线**：无 LLM 的告警与故障映射；
2. **单 Agent**：相同工具权限与预算；
3. **固定多 Agent**：每次调用全部专家 Agent；
4. **自适应多 Agent**：按证据需求、复杂度和预算选择 Agent。

在相同故障集、模型、工具与运行条件下对比成功率、成本、延迟和安全风险。不要预设结果一定提升。

## 11.4 消融实验

| 方案 | 移除能力 | 检验问题 |
|---|---|---|
| Full | 无 | 完整方案 |
| w/o Evidence Graph | 去掉证据图 | 证据关联是否降低错误结论 |
| w/o Adaptive Routing | 固定全部 Agent | 自适应调度是否节省成本 |
| w/o RAG | 不检索历史案例 | 长期知识是否真正有帮助 |
| w/o Follow-up Investigation | 不允许二轮调查 | 验证性查询是否提升正确率 |

**科学性提醒**：清晰报告失败案例、统计波动与边界条件；不要将演示环境结果外推为真实生产系统效果。

# 12. 面试讲解指南

## 12.1 60 秒项目介绍模板

> 我开发的项目是 AgentOps War Room，一个基于 LangGraph 和 MCP 的多智能体微服务故障诊断与验证平台。它解决传统故障调查需要跨日志、指标、Trace 和源码切换的问题。系统通过 Supervisor 调度 Metrics、Logs/Traces、Code 和 RCA Agent，形成带证据引用的根因假设；随后在隔离环境验证候选修复，通过服务端策略控制与人工审批决定是否在演示环境应用。工程上重点解决了多 Agent 并发状态管理、MCP 工具权限、Checkpoint 恢复、幂等执行和自动化评测。最后我在可复现故障集上比较规则、单 Agent、固定多 Agent 和自适应调度方案的准确率、延迟与成本。

*实际面试时只能描述已完成的功能及经过实测的数据。*

## 12.2 五分钟讲解结构

| 时间 | 讲述内容 | 重点 |
|---|---|---|
| 0:00–0:40 | 为什么要做 | 微服务跨系统排障的真实困难 |
| 0:40–1:30 | 全局架构 | 控制平面、目标平面、工具与数据流 |
| 1:30–2:40 | Agent 与证据链 | 路由、并发、结构化证据、RCA |
| 2:40–3:40 | 执行可靠性 | Checkpoint、幂等、沙箱与审批 |
| 3:40–4:30 | 评测结果 | 基线、消融、成本与失败案例 |
| 4:30–5:00 | 个人贡献 | 最难问题、权衡与下一步优化 |

准备一个“Payment 连接池故障”的完整演示故事：输入、证据收集、候选根因、验证、授权、结果。每一步都能打开实际页面或 Trace，而非只看聊天文本。

## 12.3 高频追问及回答要点

**Q1：为什么一定要多 Agent？** 单 Agent 可处理简单场景，因此应作为基线；复杂跨源调查需要专业上下文和可并行采证，但是否更优必须用准确率、成本和延迟证明。

**Q2：为什么选 LangGraph？** 因为需要显式状态机、条件分支、并行节点、Checkpoint、人工审批和中断恢复；LangChain 负责模型与工具。

**Q3：Checkpoint 是否保证工具只执行一次？** 不能。Checkpoint 解决流程持久化；幂等操作还需 action ID、数据库记录、唯一键与外部状态核对。

**Q4：为什么用 MCP，不直接调用 Python 函数？** 小规模本地工具使用函数更简单；MCP 帮助工具独立部署、发现、标准化与治理，但权限和安全依然由 Server 负责。

**Q5：如何降低根因幻觉？** 结构化证据，事实/假设分离，证据 ID 可追溯，缺证时主动补查，关键修复必须沙箱验证；允许输出“未确认”。

**Q6：为什么不把实时日志全放向量数据库？** 实时日志更适合时间窗、服务、Trace ID 等精确条件检索；RAG 主要用于文档、手册、历史事件等语义知识。

**Q7：并行 Agent 如何修改同一个 State？** 为聚合字段配置 Reducer，统一去重；重要字段单写入者或协调合并；审批与执行状态交给事务数据库。

**Q8：如何证明项目有效？** 固定故障注入 Ground Truth，统一工具与预算，运行规则/单 Agent/多 Agent/自适应调度对照实验，统计成功率、耗时、成本与安全违规。

## 12.4 简历表述原则

不要只写“用 LangChain 搭建了一个 Agent”。更好的四条是：

1. **编排**：基于 LangGraph 构建 Supervisor-Worker 工作流，支持并行调查、条件分支、持久化恢复。
2. **工具与知识**：用 MCP 集成日志、指标、Trace 和 Git 检索，基于 RAG 与证据结构形成可追溯诊断。
3. **安全与可靠性**：设计沙箱、策略校验、人工审批、幂等执行与回滚机制。
4. **评测**：构建可复现故障集，比较不同策略的准确率、延迟及成本，并报告真实测量值。

所有场景数量与性能改善必须在实现后填入实测数据，不应预先编造百分比。

# 13. 风险、常见误区与边界

| 常见问题 | 后果 | 推荐措施 |
|---|---|---|
| 首周就做六七个 Agent | 状态和提示词复杂，难以定位故障 | 单 Agent MVP 先行 |
| 将所有原始日志发给 LLM | 上下文超限、噪声、成本高 | 先过滤/关联/裁剪 |
| Agent 直接执行通用 Shell | 越权和误操作风险 | 声明式操作、沙箱、白名单、审批 |
| 只用三个简单故障演示 | 无法量化泛化 | 逐渐扩展到 20～30 场景 |
| 过早引入 Kubernetes 与大型 UI | 基础设施成本高，偏离主线 | Docker Compose 与三页 UI 优先 |
| 用 LLM Judge 作为唯一正确标准 | 评测偏差大 | Ground Truth + 独立程序检查 |
| 只展示成功案例 | 缺乏工程可信度 | 展示失败、回退和恢复轨迹 |

# 14. 第一周实际行动清单

- [ ] 建立 Git 仓库、虚拟环境、FastAPI 基础工程和 Pytest。
- [ ] Docker Compose 启动 PostgreSQL 与两个最小微服务。
- [ ] 完成 Order → Payment 的实际 HTTP 请求与失败处理。
- [ ] 输出结构化 JSON 日志，传播 `request_id` 和 `trace_id`。
- [ ] 接入 Prometheus，看到请求数、错误率、P95 延迟。
- [ ] 编写 Payment 超时故障的注入与重置脚本。
- [ ] 实现一个最小 LangChain Tool Calling 示例（只读）。

**第一周关键交付**：不依赖 Agent，微服务能真实发生故障，能稳定采集数据，能够重复恢复。这是后面所有效果评测的基础。

# 15. 推荐阅读与开源资源

## 15.1 官方文档

1. LangGraph 官方指南：https://docs.langchain.com/oss/python/langgraph/overview
2. LangGraph Persistence：https://docs.langchain.com/oss/python/langgraph/persistence
3. LangGraph Interrupts：https://docs.langchain.com/oss/python/langgraph/interrupts
4. MCP 官方文档：https://modelcontextprotocol.io/
5. OpenTelemetry 官方文档：https://opentelemetry.io/docs/
6. Grafana Tempo：https://grafana.com/docs/tempo/latest/
7. Grafana Loki：https://grafana.com/docs/loki/latest/
8. Docker Rootless：https://docs.docker.com/engine/security/rootless/

## 15.2 值得研读的项目

1. OpenSRE：https://github.com/Tracer-Cloud/opensre
2. Aurora：https://github.com/Arvo-AI/aurora
3. Microsoft AIOpsLab：https://github.com/microsoft/AIOpsLab
4. Langfuse：https://github.com/langfuse/langfuse
5. DeepEval：https://github.com/confident-ai/deepeval
6. PromptFoo：https://github.com/promptfoo/promptfoo
7. LangGraph 官方样例：https://github.com/langchain-ai/langgraph

**源码阅读顺序**：先 README 与系统架构，再追踪一个完整业务路径，然后阅读工具适配、状态定义、执行层和关键测试；不必从第一行逐字读完。

# 16. 最终结论

对 Agent 工程师岗位而言，最有价值的成果不是 Agent 角色数量或使用框架数量，而是能够解释并实际演示：

- 为什么在某些复杂故障上选择多 Agent，在简单问题上退化到单 Agent；
- 如何让模型使用可信的外部工具并保持事实可追溯；
- 如何设计可恢复、有权限边界且尽量避免重复副作用的长任务；
- 如何用可复现故障与独立 Ground Truth 检验系统能力；
- 如何报告成本、延迟、失败和限制，而非只展示成功动画。

**最终建议**：先完成 V1 单 Agent 诊断，再把 V2 的“证据链 + 沙箱验证 + 人工审批”做扎实，最后在 V3 上增加“成本感知自适应多 Agent 调度”与系统化评测。让项目证明：**不仅会调用 LLM，还能把 Agent 做成可运行、可观察、可恢复、可评测、可审计的工程系统。**
