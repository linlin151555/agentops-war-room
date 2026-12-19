"""Shared ceilings for one investigation, including parallel branches."""

import os

from agent.config import MODEL_MAX_RETRIES

DEADLINE_SECONDS = 180
MAX_TOOLS = 7
MAX_ROUNDS = 3
MAX_REPORT_REPAIRS = 1


def retry_budget(workflow: str) -> int:
    """独立实验组，每轮调查最多补发一个模型请求。"""
    if workflow == "rule" or os.getenv("AGENT_MODEL_RETRY_ONCE") != "1":
        return 0
    if MODEL_MAX_RETRIES != 0:
        raise ValueError("应用层重试实验要求 AGENT_MODEL_MAX_RETRIES=0")
    return 1
