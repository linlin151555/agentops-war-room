"""对运维知识库执行只读语义检索。"""

import math

from agent.config import KNOWLEDGE_MIN_SCORE
from agent.knowledge.embeddings import embed_query
from agent.knowledge.index import KnowledgeIndexError, load_index
from agent.knowledge.schemas import SearchHit, SearchResult, MAX_TOP_K


def cosine_similarity(
    a: list[float],
    b: list[float],
) -> float:
    """计算两个非零向量的余弦相似度。"""

    if not a or len(a) != len(b):
        raise ValueError("向量不能为空且维度必须一致")

    dot = sum(
        x * y
        for x, y in zip(a, b, strict=True)
    )

    norm_a = math.sqrt(
        sum(x * x for x in a)
    )

    norm_b = math.sqrt(
        sum(y * y for y in b)
    )

    if norm_a == 0 or norm_b == 0:
        raise ValueError("零向量无法计算余弦相似度")

    score = dot / (norm_a * norm_b)

    if not math.isfinite(score):
        raise ValueError("余弦相似度计算结果无效")

    return max(-1.0, min(1.0, score))


def search_runbooks(
    query: str,
    top_k: int = 3,
    *,
    min_score: float | None = None,
) -> SearchResult:
    """根据用户问题检索相关运维手册。"""

    query = query.strip()

    if not query:
        raise ValueError("检索问题不能为空")

    if not 1 <= top_k <= MAX_TOP_K:
        raise ValueError(f"top_k 必须在 1 到 {MAX_TOP_K} 之间")

    threshold = (
        KNOWLEDGE_MIN_SCORE
        if min_score is None
        else min_score
    )

    if not -1.0 <= threshold <= 1.0:
        raise ValueError("相似度阈值必须在 -1 到 1 之间")

    index = load_index()

    query_vector = embed_query(query)

    if len(query_vector) != index.dimension:
        raise KnowledgeIndexError("问题向量与知识索引维度不一致，请重新建库")

    candidates = []

    for item in index.items:
        try:
            score = cosine_similarity(
                query_vector,
                item.vector,
            )

        except ValueError as exc:
            raise KnowledgeIndexError(f"知识向量无效：{item.chunk.chunk_id}") from exc

        if score < threshold:
            continue

        candidates.append(
            SearchHit(
                score=score,
                chunk=item.chunk,
            )
        )

    candidates.sort(
        key=lambda hit: hit.score,
        reverse=True,
    )

    hits = []
    seen = set()

    for hit in candidates:
        text = hit.chunk.text.strip()
        if text in seen:
            continue

        seen.add(text)
        hits.append(hit)

        if len(hits) >= top_k:
            break

    if not hits:
        return SearchResult(
            query=query,
            hits=[],
            message="当前手册没有覆盖这个问题。",
        )

    return SearchResult(
        query=query,
        hits=hits,
    )