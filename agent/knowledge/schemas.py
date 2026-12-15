"""知识库的文档块及元数据结构。"""

from typing import Literal

from pydantic import Field, field_validator

from agent.schemas import StrictModel

MAX_TOP_K = 10

class KnowledgeChunk(StrictModel):
    """从运维手册中切分得到的一个独立知识块。"""

    chunk_id: str
    doc_id: str
    version: str

    title: str
    section: str

    source_path: str
    references: str

    text: str = Field(min_length=1)

    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    def embedding_text(self) -> str:
        """构造后续送给 Embedding 模型的文本。"""

        return f"{self.title}\n{self.section}\n{self.text}"


class IndexedChunk(StrictModel):
    """已完成向量化的知识块。"""

    chunk: KnowledgeChunk

    vector: list[float] = Field(min_length=1)


class KnowledgeIndex(StrictModel):
    """一次完整构建的知识向量索引。"""

    embedding_model: str

    model_digest: str

    dimension: int = Field(gt=0)

    chunking_version: str

    created_at: str

    items: list[IndexedChunk] = Field(min_length=1)


class SearchHit(StrictModel):
    """单条知识检索命中结果。"""

    score: float

    chunk: KnowledgeChunk


class SearchResult(StrictModel):
    """知识检索的完整返回结果。"""

    query: str

    hits: list[SearchHit]

    message: str | None = None


class KnowledgeRequest(StrictModel):
    """知识检索与知识问答的请求参数。"""

    query: str = Field(
        min_length=1,
        max_length=500,
    )

    top_k: int = Field(
        default=3,
        ge=1,
        le=MAX_TOP_K,
        strict=True,
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("问题不能为空")

        return value


class AnswerItem(StrictModel):
    """模型生成的一条带引用的排查建议。"""

    text: str = Field(
        min_length=1,
        max_length=1000,
    )

    chunk_ids: list[str] = Field(
        min_length=1,
        max_length=MAX_TOP_K,
    )

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("回答内容不能为空")

        return value


class AnswerDraft(StrictModel):
    """聊天模型生成的原始结构化回答。"""

    answers: list[AnswerItem] = Field(max_length=6)


class KnowledgeAnswer(StrictModel):
    """完成引用校验后返回给用户的知识问答结果。"""

    query: str

    status: Literal[
        "answered",
        "no_hits",
        "insufficient_knowledge",
        "fallback",
    ]

    answers: list[AnswerItem] = Field(default_factory=list)

    hits: list[SearchHit]

    message: str | None = None