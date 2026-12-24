"""本地向量化：零依赖、零费用、确定性的 hashed TF-IDF 表示。

默认 provider 完全离线：把 token 哈希到固定维度并做 L2 归一化，
用稀疏 dict 存进 SQLite，检索时算余弦。语义能力弱于模型 embedding，
但足以支撑「代码空间里找 XX」这类检索，且不需要下载模型或调用 API。

可通过 WORKBENCH_EMBEDDING=openai 切换到 OpenAI embedding（会产生费用，
仅在显式设置且 WORKBENCH_LLM=1 时生效）。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Protocol

from workbench.config import settings

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,40}|[0-9]{1,8}|[\u4e00-\u9fff]+")
_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "from", "that", "this", "def", "class", "import",
     "return", "self", "none", "true", "false", "not", "are", "was", "you", "our",
     "的", "了", "在", "是", "和", "与", "或", "一个", "这个", "那个", "可以"}
)


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        if raw in _STOPWORDS:
            continue
        if "\u4e00" <= raw[0] <= "\u9fff":
            # 中文按单字 + 相邻双字切，兼顾短查询与词序
            tokens.extend(raw[i] for i in range(len(raw)) if len(raw) > 1 or i == 0)
            tokens.extend(raw[i:i + 2] for i in range(len(raw) - 1))
        else:
            tokens.append(raw)
            # 驼峰 / 下划线拆分，提升代码符号命中率
            for part in re.split(r"[_\-.]|(?<=[a-z])(?=[A-Z])", raw):
                if part and len(part) >= 2 and part != raw:
                    tokens.append(part.lower())
    return tokens


class EmbeddingProvider(Protocol):
    name: str

    def embed(self, text: str) -> dict[int, float]: ...


class LocalHashEmbedding:
    """归一化后的稀疏 hashed-TF 向量；key 为桶下标，value 为权重。"""

    name = "local-hash-tfidf"

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim

    def embed(self, text: str) -> dict[int, float]:
        counts: dict[int, float] = {}
        for token in tokenize(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            bucket = int.from_bytes(digest, "big") % self.dim
            counts[bucket] = counts.get(bucket, 0.0) + 1.0
        if not counts:
            return {}
        # sublinear TF 抑制高频噪声
        weighted = {k: 1.0 + math.log(v) for k, v in counts.items()}
        norm = math.sqrt(sum(v * v for v in weighted.values()))
        return {k: v / norm for k, v in weighted.items()}


class OpenAIEmbedding:
    """可选 provider：仅在显式开启时使用，需 OPENAI_API_KEY。"""

    name = "openai"

    def __init__(self, model: str = "text-embedding-3-small") -> None:
        from openai import OpenAI  # 延迟导入，避免离线路径被拖慢

        self.model = model
        self.client = OpenAI()

    def embed(self, text: str) -> dict[int, float]:
        response = self.client.embeddings.create(model=self.model, input=text[:8000])
        vec = response.data[0].embedding
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return {i: v / norm for i, v in enumerate(vec) if v}


_provider: EmbeddingProvider | None = None


def provider() -> EmbeddingProvider:
    global _provider
    if _provider is None:
        if settings.embedding_provider == "openai" and settings.use_llm:
            _provider = OpenAIEmbedding()
        else:
            _provider = LocalHashEmbedding(settings.embedding_dim)
    return _provider


def vector_to_json(vec: dict[int, float]) -> str:
    return json.dumps({str(k): round(v, 6) for k, v in vec.items()}, separators=(",", ":"))


def vector_from_json(raw: str) -> dict[int, float]:
    try:
        return {int(k): float(v) for k, v in json.loads(raw).items()}
    except (ValueError, TypeError):
        return {}


def cosine(a: dict[int, float], b: dict[int, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


def keyword_bonus(query: str, content: str) -> float:
    """原始 token 精确命中加权，弥补 hashing 丢掉的词面信息。"""
    q_tokens = set(tokenize(query))
    if not q_tokens:
        return 0.0
    lowered = content.lower()
    hits = sum(1 for t in q_tokens if len(t) >= 2 and t in lowered)
    return min(0.25, hits / max(4, len(q_tokens)) * 0.25)
