"""单 Agent 调查过程中的共享状态。"""

from dataclasses import dataclass
from typing import Annotated, NotRequired, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph import add_messages

from agent.schemas import Evidence, IncidentCreate


@dataclass
class InvestigationProgress:
    """图被中途取消或抛出异常时仍可读取的已发起次数。"""

    model_rounds: int = 0
    tool_attempts: int = 0
    model_calls: int = 0


class InvestigationState(TypedDict):
    incident: IncidentCreate
    messages: Annotated[list[BaseMessage], add_messages]
    evidence: dict[str, Evidence]
    successful_queries: NotRequired[dict[str, str]]
    known_traces: dict[str, str]
    tool_errors: list[str]
    model_rounds: int
    tool_attempts: int
    report_draft: str
    evidence_map: NotRequired[dict[str, str]]
    report_error: NotRequired[str]
    report_repair: NotRequired[dict]
    model_calls: NotRequired[int]
