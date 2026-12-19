"""多 Agent 首轮调查的共享状态。"""

from typing import Annotated, Literal, NotRequired, TypedDict

from agent.schemas import Evidence, IncidentCreate


ExpertName = Literal["metrics", "logs_traces"]


class PlannedTask(TypedDict):
    expert: ExpertName
    question: str
    tool_budget: int
    reason: str


class BranchResult(TypedDict):
    task_id: str
    expert: ExpertName
    status: Literal["ok", "partial", "failed", "skipped"]
    evidence: list[Evidence]
    tool_attempts: int
    tool_errors: list[str]
    unresolved: list[str]
    model_calls: int


def merge_branch_results(
    current: dict[str, BranchResult],
    update: dict[str, BranchResult],
) -> dict[str, BranchResult]:
    return {**current, **update}


class PaymentCheck(TypedDict):
    task_id: str
    service_name: Literal["payment"]
    tool_budget: int
    evidence_id: str
    question: str
    reason: str


class PaymentAvailability(PaymentCheck):
    expert: Literal["metrics"]
    tool_name: Literal["query_metrics"]
    metric: Literal["up"]


class PaymentLogs(PaymentCheck):
    expert: Literal["logs_traces"]
    tool_name: Literal["query_logs"]
    match_key: Literal["trace_id", "request_id"]
    match_value: str
    event: Literal["db_pool_wait_timeout"] | None


FollowupPlan = PaymentAvailability | PaymentLogs


class MultiInvestigationState(TypedDict):
    incident: IncidentCreate
    investigation_id: str
    plan: NotRequired[dict[str, PlannedTask]]
    branch_results: Annotated[dict[str, BranchResult], merge_branch_results]
    evidence: NotRequired[dict[str, Evidence]]
    tool_errors: NotRequired[list[str]]
    missing_evidence: NotRequired[list[str]]
    followup_plan: NotRequired[FollowupPlan | None]
    tool_attempts: NotRequired[int]
    model_rounds: NotRequired[int]
    model_calls: NotRequired[int]
    report_draft: NotRequired[str]
    evidence_map: NotRequired[dict[str, str]]
    report_error: NotRequired[str]
    report_repair: NotRequired[dict]
