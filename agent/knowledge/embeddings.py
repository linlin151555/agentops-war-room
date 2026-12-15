"""调用本地 Ollama 服务生成知识向量。"""

import math

import httpx

from agent.config import (
    EMBEDDING_BASE_URL,
    EMBEDDING_MODEL,
    EMBEDDING_TIMEOUT_SECONDS,
)


class EmbeddingError(RuntimeError):
    """Embedding 服务调用失败或返回无效数据。"""


def _request(
    method: str,
    path: str,
    payload: dict | None = None,
) -> dict:
    """向本地 Ollama 服务发送请求。"""

    try:
        response = httpx.request(
            method,
            f"{EMBEDDING_BASE_URL}{path}",
            json=payload,
            timeout=EMBEDDING_TIMEOUT_SECONDS,
            trust_env=False,
        )

        response.raise_for_status()

        data = response.json()

    except httpx.TimeoutException as exc:
        raise EmbeddingError(
            "Embedding 服务请求超时"
        ) from exc

    except httpx.ConnectError as exc:
        raise EmbeddingError(
            "无法连接 Ollama，请检查本地服务是否启动"
        ) from exc

    except httpx.HTTPStatusError as exc:
        raise EmbeddingError(
            f"Embedding 服务返回 HTTP {exc.response.status_code}"
        ) from exc

    except (httpx.HTTPError, ValueError) as exc:
        raise EmbeddingError(
            "Embedding 服务请求失败或响应格式错误"
        ) from exc

    if not isinstance(data, dict):
        raise EmbeddingError("Embedding 响应必须为 JSON 对象")

    return data


def get_model_digest() -> str:
    """读取本地 Embedding 模型的实际版本摘要。"""

    data = _request("GET", "/api/tags")

    models = data.get("models")

    if not isinstance(models, list):
        raise EmbeddingError("无法读取 Ollama 模型列表")

    for model in models:
        if not isinstance(model, dict):
            continue

        if model.get("name") == EMBEDDING_MODEL:
            digest = model.get("digest")

            if isinstance(digest, str) and digest:
                return digest

    raise EmbeddingError(
        f"未找到模型 {EMBEDDING_MODEL}，请先使用 ollama pull 下载"
    )


def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量将文本转换为稠密向量。"""

    if not texts:
        raise ValueError("待向量化的文本不能为空")

    if any(not text.strip() for text in texts):
        raise ValueError("不能向量化空白文本")

    data = _request(
        "POST",
        "/api/embed",
        {
            "model": EMBEDDING_MODEL,
            "input": texts,
            "truncate": False,
        },
    )

    vectors = data.get("embeddings")

    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise EmbeddingError("返回的向量数量与输入文本数量不一致")

    dimension = None

    for vector in vectors:
        if not isinstance(vector, list) or not vector:
            raise EmbeddingError("服务返回了空向量")

        if not all(
            type(value) in (int, float) and math.isfinite(value)
            for value in vector
        ):
            raise EmbeddingError("向量中存在无效数值")

        if not any(vector):
            raise EmbeddingError("服务返回了零向量")

        if dimension is None:
            dimension = len(vector)

        elif len(vector) != dimension:
            raise EmbeddingError("同一批向量的维度不一致")

    return vectors


def embed_query(query: str) -> list[float]:
    """将单个用户问题转换为向量。"""

    return embed_texts([query.strip()])[0]