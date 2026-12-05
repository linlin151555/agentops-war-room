"""Agent 查询证据的工具函数。"""
from datetime import datetime
from agent.config import (
    PROMETHEUS_URL,
    LOKI_URL,
    TEMPO_URL,
)
from agent.schemas import validate_log_query
from app.observability.queries import EvidenceClient

def _create_client() -> EvidenceClient:
    """创建使用项目配置的证据查询客户端。"""

    return EvidenceClient(
        prometheus=PROMETHEUS_URL,
        loki=LOKI_URL,
        tempo=TEMPO_URL,
    )

def query_metrics(
    service_name: str,
    start: datetime,
    end: datetime,
    metric: str = "up",
) -> dict:
    """查询指定服务、指定时间范围内的一种指标。"""

    with _create_client() as client:
        result = client.query_metrics(
            service=service_name,
            start=start,
            end=end,
            metric=metric,
        )

    return result

def query_logs(
    service_name: str,
    start: datetime,
    end: datetime,
    *,
    request_id: str | None = None,
    trace_id: str | None = None,
    event: str | None = None,
    limit: int = 50,
) -> dict:
    """查询业务日志，可按请求、调用链或事件进行过滤。"""

    validate_log_query(event, limit)
    with _create_client() as client:
        return client.query_logs(
            service=service_name,
            start=start,
            end=end,
            request_id=request_id,
            trace_id=trace_id,
            event=event,
            limit=limit,
        )

def search_traces(
    service_name: str,
    start: datetime,
    end: datetime,
) -> dict:
    """搜索指定服务、指定时间范围内的调用链。通常返回一组候选调用链的信息，其中包含 Trace ID。"""

    with _create_client() as client:
        return client.search_traces(
            service=service_name,
            start=start,
            end=end,
        )

def get_trace(trace_id: str) -> dict:
    """根据真实 Trace ID 获取调用链详情。有各个 Span，例如 Order 接收请求、调用 Payment、Payment 执行数据库操作等。"""

    with _create_client() as client:
        return client.get_trace(trace_id=trace_id)


if __name__ == "__main__":
    import json
    from datetime import timedelta, timezone

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=5)

    # 每次先试一种查询。
    result = query_metrics(
        service_name="order",
        start=start_time,
        end=end_time,
        metric="up",
    )

    print(json.dumps(result, ensure_ascii=False, indent=2))
