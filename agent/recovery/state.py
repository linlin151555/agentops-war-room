"""恢复任务的图状态。"""

from typing import Literal, NotRequired, TypedDict


class RecoveryState(TypedDict):
    # 创建恢复任务时初始化
    remediation_id: str
    incident_id: str

    # 调查节点写入
    investigation_id: NotRequired[str]
    investigation_summary: NotRequired[str]
    evidence_ids: NotRequired[list[str]]
    report_ref: NotRequired[str]

    # 方案准备和策略校验节点写入
    policy_status: NotRequired[Literal["prepared", "rejected"]]
    rejection_reason: NotRequired[str]

    action_id: NotRequired[str]
    action_summary: NotRequired[str]
    plan_digest: NotRequired[str]

    target: NotRequired[str]
    target_environment: NotRequired[str]
    baseline_id: NotRequired[str]

    # 验证节点写入
    verification_id: NotRequired[str]
    verification_passed: NotRequired[bool]
    verification_environment: NotRequired[str]
    verification_reason: NotRequired[str | None]

    # 等待审批节点恢复后写入
    approval_id: NotRequired[str]
    approval_decision: NotRequired[
        Literal["approve", "reject", "conflict"]
    ]

    # 正式目标环境执行结果
    execution_status: NotRequired[str]
    execution_reason: NotRequired[str | None]
    post_check_passed: NotRequired[bool | None]