"""加载 Markdown 运维手册并切分为知识块。"""

import re
from hashlib import sha256
from pathlib import Path

from agent.config import PROJECT_ROOT, EMBEDDING_MODEL
from agent.knowledge.schemas import KnowledgeChunk, IndexedChunk, KnowledgeIndex
from agent.knowledge.embeddings import embed_texts, get_model_digest
from agent.schemas import now_utc
from agent.storage import json_bytes, write_atomic


RUNBOOK_DIR = PROJECT_ROOT / "knowledge" / "runbooks"
INDEX_DIR = PROJECT_ROOT / "artifacts" / "knowledge"
INDEX_PATH = INDEX_DIR / "index.json"

EMBEDDING_BATCH_SIZE = 8
CHUNKING_VERSION = "markdown-v1"
MAX_CHUNK_CHARS = 600


def split_section(
    text: str,
    max_chars: int = MAX_CHUNK_CHARS,
) -> list[str]:
    """优先按自然段组合知识块，过长段落再按字符拆分。"""

    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")

    text = text.strip()

    if not text:
        return []

    if len(text) <= max_chars:
        return [text]

    paragraphs = re.split(r"\n\s*\n", text)

    chunks = []
    current = ""

    for paragraph in paragraphs:
        paragraph = paragraph.strip()

        if not paragraph:
            continue

        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""

            for start in range(0, len(paragraph), max_chars):
                part = paragraph[start:start + max_chars].strip()

                if part:
                    chunks.append(part)

            continue

        candidate = (
            f"{current}\n\n{paragraph}"
            if current
            else paragraph
        )

        if len(candidate) > max_chars:
            chunks.append(current)
            current = paragraph

        else:
            current = candidate

    if current:
        chunks.append(current)

    return chunks


def parse_runbook(path: Path) -> list[KnowledgeChunk]:
    """读取一份符合项目格式约定的 Markdown 手册。"""

    content = path.read_text(encoding="utf-8-sig").strip()

    parts = re.split(
        r"^##[ \t]+(.+?)[ \t]*$",
        content,
        flags=re.MULTILINE,
    )

    header = parts[0]

    title_match = re.search(
        r"^#[ \t]+(.+)$",
        header,
        flags=re.MULTILINE,
    )

    version_match = re.search(
        r"^版本[：:][ \t]*(.+)$",
        header,
        flags=re.MULTILINE,
    )

    references_match = re.search(
        r"^来源[：:][ \t]*(.+)$",
        header,
        flags=re.MULTILINE,
    )

    if not title_match or not version_match or not references_match:
        raise ValueError(f"{path.name} 缺少标题、版本或来源")

    if len(parts) == 1:
        raise ValueError(f"{path.name} 缺少二级标题")

    doc_id = path.stem
    title = title_match.group(1).strip()
    version = version_match.group(1).strip()
    references = references_match.group(1).strip()

    if not title or not version or not references:
        raise ValueError(f"{path.name} 的标题、版本和来源不能为空")

    source_path = path.relative_to(PROJECT_ROOT).as_posix()

    chunks = []

    for index in range(1, len(parts), 2):
        section = parts[index].strip()
        body = parts[index + 1].strip()

        if not section or not body:
            raise ValueError(
                f"{path.name} 存在空标题或空小节"
            )

        section_number = (index + 1) // 2

        texts = split_section(body)

        for part_number, text in enumerate(texts, start=1):
            chunk_id = (
                f"{doc_id}:{version}:"
                f"{section_number:02d}:{part_number:02d}"
            )

            content_hash = sha256(f"{title}\n{section}\n{text}".encode("utf-8")).hexdigest()

            chunk = KnowledgeChunk(
                chunk_id=chunk_id,
                doc_id=doc_id,
                version=version,
                title=title,
                section=section,
                source_path=source_path,
                references=references,
                text=text,
                content_hash=content_hash,
            )

            chunks.append(chunk)

    return chunks


def load_chunks() -> list[KnowledgeChunk]:
    """按文件名顺序加载全部运维手册。"""

    paths = sorted(RUNBOOK_DIR.glob("*.md"))

    if not paths:
        raise FileNotFoundError(f"未找到运维手册：{RUNBOOK_DIR}")

    chunks = []

    for path in paths:
        chunks.extend(parse_runbook(path))

    return chunks


class KnowledgeIndexError(RuntimeError):
    """知识索引缺失、损坏或版本过期。"""


def build_index() -> KnowledgeIndex:
    """读取全部手册，批量向量化并原子替换知识索引。"""

    chunks = load_chunks()
    digest = get_model_digest()
    items = []
    dimension = None

    for start in range(0, len(chunks), EMBEDDING_BATCH_SIZE):
        batch = chunks[start:start + EMBEDDING_BATCH_SIZE]
        texts = [
            chunk.embedding_text()
            for chunk in batch
        ]
        vectors = embed_texts(texts)

        for chunk, vector in zip(batch, vectors, strict=True):
            if dimension is None:
                dimension = len(vector)
            elif len(vector) != dimension:
                raise KnowledgeIndexError("不同批次的向量维度不一致")

            items.append(
                IndexedChunk(
                    chunk=chunk,
                    vector=vector,
                )
            )

    if not items or dimension is None:
        raise KnowledgeIndexError("没有可以建立索引的知识块")

    if get_model_digest() != digest:
        raise KnowledgeIndexError(
            "建库期间模型发生变化，请重新建立索引"
        )

    index = KnowledgeIndex(
        embedding_model=EMBEDDING_MODEL,
        model_digest=digest,
        dimension=dimension,
        chunking_version=CHUNKING_VERSION,
        created_at=now_utc().isoformat(),
        items=items,
    )

    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    write_atomic(
        INDEX_PATH,
        json_bytes(index.model_dump(mode="json")),
    )

    return index


def load_index() -> KnowledgeIndex:
    """加载索引并检查模型、切分版本和原始知识是否一致。"""

    if not INDEX_PATH.is_file():
        raise KnowledgeIndexError("知识索引不存在，请先运行 index_runbooks")

    try:
        index = KnowledgeIndex.model_validate_json(INDEX_PATH.read_bytes())

    except (OSError, ValueError) as exc:
        raise KnowledgeIndexError("知识索引无法读取或格式错误，请重新建库") from exc

    if index.embedding_model != EMBEDDING_MODEL:
        raise KnowledgeIndexError("Embedding 模型配置已变化，请重新建库")

    if index.chunking_version != CHUNKING_VERSION:
        raise KnowledgeIndexError("知识切分版本已变化，请重新建库")

    if index.model_digest != get_model_digest():
        raise KnowledgeIndexError("Embedding 模型版本已变化，请重新建库")

    if any(
        len(item.vector) != index.dimension
        for item in index.items
    ):
        raise KnowledgeIndexError("索引中的向量维度不一致")

    try:
        current_chunks = load_chunks()

    except (OSError, ValueError) as exc:
        raise KnowledgeIndexError("原始知识手册缺失或格式错误") from exc

    indexed_chunks = [item.chunk for item in index.items]

    if current_chunks != indexed_chunks:
        raise KnowledgeIndexError("知识手册内容已变化，请重新建库")

    return index