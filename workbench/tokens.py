"""分层 token 估算：区分 ASCII / CJK / 其他。

上游 ``services/token_estimation.py`` 用 ``(len(text) + 3) // 4``，对中文低估
3–5 倍。本模块按字符类别分别估算：ASCII 约 4 字符 / token，CJK 约 1.15
token / 字，全角标点单独计数。

只服务预算与截断，不追求与具体 tokenizer 逐 token 对齐；接入真实 provider
后可用回传的 ``prompt_tokens`` 校准 ``CJK_TOKENS_PER_CHAR``（设计文档 T-3）。
"""

from __future__ import annotations

import math
import re

CJK_TOKENS_PER_CHAR = 1.15
ASCII_CHARS_PER_TOKEN = 4.0

# CJK 统一表意文字 + 扩展 A + 兼容表意 + 假名 + 全角符号 / 中文标点
_CJK_RE = re.compile(r"[\u2e80-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")

TRUNCATE_MARKER = "\n…（已截断）"


def estimate_tokens(text: str) -> int:
    """估算一段文本的 token 数，空文本返回 0。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return max(1, int(math.ceil(other / ASCII_CHARS_PER_TOKEN + cjk * CJK_TOKENS_PER_CHAR)))


def truncate_to_tokens(
    text: str,
    budget: int,
    *,
    marker: str = TRUNCATE_MARKER,
) -> tuple[str, bool]:
    """按 token 预算截断，优先在行边界收口。

    返回 ``(截断后的文本, 是否发生了截断)``。单行本身超预算时退化为按字符
    粗切，保证不会整段丢弃。
    """
    if budget <= 0 or estimate_tokens(text) <= budget:
        return text, False

    lines = text.splitlines()
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = estimate_tokens(line) + 1
        if used + cost > budget:
            break
        kept.append(line)
        used += cost

    if not kept:
        approx = max(1, int(budget / CJK_TOKENS_PER_CHAR))
        return text[:approx].rstrip() + marker, True
    return "\n".join(kept).rstrip() + marker, True
