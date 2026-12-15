"""离线构建运维知识库的向量索引。"""

from time import perf_counter

from agent.knowledge.embeddings import EmbeddingError
from agent.knowledge.index import (
    INDEX_PATH,
    KnowledgeIndexError,
    build_index,
)


def main() -> None:
    started = perf_counter()

    print("Loading runbooks and generating embeddings...")

    try:
        index = build_index()

    except (
        EmbeddingError,
        KnowledgeIndexError,
        OSError,
        ValueError,
    ) as exc:
        raise SystemExit(f"Index build failed: {exc}") from exc

    elapsed = perf_counter() - started

    documents = {
        item.chunk.doc_id
        for item in index.items
    }

    print()
    print("Knowledge index built successfully.")
    print(f"Documents: {len(documents)}")
    print(f"Chunks: {len(index.items)}")
    print(f"Model: {index.embedding_model}")
    print(f"Model digest: {index.model_digest}")
    print(f"Dimension: {index.dimension}")
    print(f"Chunking version: {index.chunking_version}")
    print(f"Elapsed: {elapsed:.2f}s")
    print(f"Index path: {INDEX_PATH}")


if __name__ == "__main__":
    main()