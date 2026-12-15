"""调查任务与证据的数据结构。"""

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)
from app.observability.queries import utc, window


# 当前允许调查的服务。
ServiceName = Literal["order", "payment"]
MAX_LOG_ROWS = 100
BUSINESS_EVENTS = frozenset({
    "request_completed", "order_created", "order_completed",
    "payment_started", "payment_completed", "payment_timeout", "payment_unavailable",
    "payment_db_pool_timeout", "db_pool_wait_timeout",
})


def validate_log_query(event: str | None, limit: int) -> None:
    if event is not None and (not isinstance(event, str) or event not in BUSINESS_EVENTS):
        raise ValueError("不支持查询该业务事件")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LOG_ROWS:
        raise ValueError(f"日志行数必须是 1 到 {MAX_LOG_ROWS} 的整数")


def now_utc() -> datetime:
    """返回带时区的当前 UTC 时间。"""
    return datetime.now(timezone.utc)


class StrictModel(BaseModel):
    """禁止输入未声明的字段。"""
    model_config = ConfigDict(extra="forbid")


class IncidentCreate(StrictModel):
    """用户创建调查问题时，需要提供的数据。"""

    service_name: ServiceName
    start: AwareDatetime
    end: AwareDatetime
    symptom: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_window(self):
        self.start, self.end = window(
            self.service_name,
            self.start,
            self.end,
        )
        return self


class Incident(IncidentCreate):
    """系统保存的调查问题。"""

    incident_id: str = Field(
        default_factory=lambda: f"inc_{uuid4().hex}"
    )
    created_at: AwareDatetime = Field(default_factory=now_utc)


class InvestigationSummary(StrictModel):
    """事件列表中的调查摘要。"""

    investigation_id: str
    status: Literal[
        "queued",
        "running",
        "completed",
        "failed",
        "timed_out",
    ]
    workflow: Literal["single", "multi"]
    updated_at: AwareDatetime


class IncidentListItem(Incident):
    """包含历史调查摘要的事件。"""

    investigations: list[InvestigationSummary]


class IncidentListResponse(StrictModel):
    """事件列表接口响应。"""

    items: list[IncidentListItem]


class Evidence(StrictModel):
    """一次成功查询形成的证据记录。"""

    # 身份与归属
    evidence_id: str
    investigation_id: str

    # 来源与种类
    source: Literal["prometheus", "loki", "tempo"]
    kind: Literal["metrics", "logs", "trace_search", "trace"]
    service_names: list[ServiceName] = Field(
        min_length=1,
        max_length=2,
    )

    # 被调查的时间范围，以及实际查询时间
    start: AwareDatetime
    end: AwareDatetime
    retrieved_at: AwareDatetime = Field(default_factory=now_utc)

    # 查询参数与原始文件位置
    query: dict[str, Any]
    raw_ref: str
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    # 整理后的事实
    summary: str = Field(min_length=1, max_length=2000)
    observations: dict[str, Any]
    quality: Literal["observed", "empty"]
    truncated: bool = False

    @model_validator(mode="after")
    def validate_times(self):
        self.start, self.end = window(
            self.service_names[0],
            self.start,
            self.end,
        )
        self.retrieved_at = utc(self.retrieved_at)
        return self


if __name__ == "__main__":
    from datetime import timedelta

    end_time = now_utc()
    start_time = end_time - timedelta(minutes=5)

    incident = Incident(
        service_name="order",
        start=start_time,
        end=end_time,
        symptom="创建订单出现超时",
    )

    print(incident.model_dump_json(indent=2))
