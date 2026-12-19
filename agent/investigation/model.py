"""创建诊断模型，并绑定允许使用的查询工具。"""

import os

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel

from agent.config import (
    MODEL_PROVIDER,
    MODEL_NAME,
    MODEL_API_KEY,
    MODEL_BASE_URL,
    MODEL_TIMEOUT_SECONDS,
    MODEL_MAX_RETRIES,
)
from agent.tools import (
    query_metrics,
    query_logs,
    search_traces,
    get_trace,
)


# 工具名与真实 Python 函数的对应关系。
TOOL_REGISTRY = {
    "query_metrics": query_metrics,
    "query_logs": query_logs,
    "search_traces": search_traces,
    "get_trace": get_trace,
}


def reasoning_options(role: str, override: str | None = None) -> dict[str, str]:
    """仅为 GLM-5.4 调查请求设置档位。复杂事件可显式覆盖本次运行。"""
    if MODEL_NAME.lower() != "glm-5.4":
        if override:
            raise ValueError("当前思考档位实验仅适用于 glm-5.4")
        return {}
    effort = override or os.getenv("AGENT_REASONING_EFFORT", "").strip().lower() or "low"
    if effort not in ("low", "high", "max"):
        raise ValueError("AGENT_REASONING_EFFORT 仅支持 low、high、max")
    return {"reasoning_effort": effort}


def report_options(override: str | None = None, *, structured: bool = True) -> dict:
    """仅向已适配的报告接口传递 JSON 模式，保留原始消息和用量。"""
    options = reasoning_options("report", override)
    if structured and MODEL_PROVIDER == "openai" and MODEL_NAME.lower() == "glm-5.4":
        return {**options, "response_format": {"type": "json_object"}}
    return options


def build_model(*, timeout_seconds: float | None = None) -> BaseChatModel:
    """按照配置创建基础聊天模型。"""

    if not MODEL_PROVIDER:
        raise ValueError("请设置 AGENT_MODEL_PROVIDER")

    if not MODEL_NAME:
        raise ValueError("请设置 AGENT_MODEL")

    if not MODEL_API_KEY:
        raise ValueError("请设置 AGENT_API_KEY")

    options = {
        "api_key": MODEL_API_KEY,
        "timeout": MODEL_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds,
        "max_retries": MODEL_MAX_RETRIES,
    }

    if MODEL_BASE_URL:
        options["base_url"] = MODEL_BASE_URL

    return init_chat_model(
        model=MODEL_NAME,
        model_provider=MODEL_PROVIDER,
        **options,
    )


def build_agent_model():
    """创建能够提出查询工具调用请求的诊断模型。"""

    model = build_model()
    tools = list(TOOL_REGISTRY.values())

    return model.bind_tools(tools)


if __name__ == "__main__":
    from datetime import timedelta

    from langchain_core.messages import HumanMessage, SystemMessage

    from agent.schemas import now_utc, IncidentCreate
    from agent.investigation.prompts import build_investigation_messages

    end = now_utc()
    start = end - timedelta(minutes=5)

    model = build_agent_model()

    incident = IncidentCreate(
        service_name="order",
        start=start,
        end=end,
        symptom="请检查这段时间内 Order 的 up 指标，确认有没有抓取失败。",
    )
    messages = build_investigation_messages(incident)

    response = model.invoke(messages)

    print("模型文本：")
    print(response.content)

    print("工具调用请求：")
    print(response.tool_calls)
