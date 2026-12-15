"""执行知识检索增强生成并校验回答引用。"""

import asyncio
import logging
import re

from pydantic import ValidationError

from agent.investigation.model import build_model
from agent.knowledge.prompts import build_messages
from agent.knowledge.schemas import AnswerDraft, KnowledgeAnswer, SearchResult
from agent.knowledge.search import search_runbooks


logger = logging.getLogger(__name__)


class CitationError(ValueError):
    """模型回答引用了本次检索之外的知识块。"""


def parse_answer(text: str) -> AnswerDraft:
    """解析聊天模型返回的结构化回答。"""

    text = text.strip()

    fenced = re.fullmatch(
        r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )

    if fenced:
        text = fenced.group(1)

    return AnswerDraft.model_validate_json(text)


def validate_citations(
    draft: AnswerDraft,
    result: SearchResult,
) -> None:
    """确保每条建议仅引用本次实际命中的知识块。"""

    allowed_ids = {
        hit.chunk.chunk_id
        for hit in result.hits
    }

    for answer in draft.answers:
        cited_ids = set(answer.chunk_ids)

        if len(cited_ids) != len(answer.chunk_ids):
            raise CitationError("同一条建议存在重复引用")

        unknown_ids = cited_ids - allowed_ids

        if unknown_ids:
            raise CitationError("回答包含未检索到的知识引用")


async def ask_runbooks(
    query: str,
    top_k: int = 3,
) -> KnowledgeAnswer:
    """检索运维手册，并生成带有真实知识引用的回答。"""

    result = await asyncio.to_thread(
        search_runbooks,
        query,
        top_k,
    )

    if not result.hits:
        return KnowledgeAnswer(
            query=result.query,
            status="no_hits",
            hits=[],
            message=result.message,
        )

    messages = build_messages(result)

    try:
        model = build_model()

        reply = await model.ainvoke(messages)

    except Exception as exc:
        logger.warning(
            "Knowledge model request failed: %s",
            type(exc).__name__,
        )

        return KnowledgeAnswer(
            query=result.query,
            status="fallback",
            hits=result.hits,
            message="知识回答生成失败，请直接查看检索到的手册原文。",
        )

    try:
        draft = parse_answer(reply.text)

        validate_citations(draft, result)

    except (ValidationError, CitationError) as exc:
        logger.warning(
            "Knowledge answer validation failed: %s",
            type(exc).__name__,
        )

        return KnowledgeAnswer(
            query=result.query,
            status="fallback",
            hits=result.hits,
            message="模型回答格式或引用校验失败，已保留手册原文。",
        )

    if not draft.answers:
        return KnowledgeAnswer(
            query=result.query,
            status="insufficient_knowledge",
            hits=result.hits,
            message="找到了相关手册，但现有内容不足以回答该问题。",
        )

    return KnowledgeAnswer(
        query=result.query,
        status="answered",
        answers=draft.answers,
        hits=result.hits,
    )