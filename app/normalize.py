"""文本归一化与引用（quote）校验工具。

校验原则：模型自报的页码不可信；quote 必须能在所属条款原文中匹配到
（归一化后比较：去空白 + 全半角统一 NFKC + 小写），并用原文真实片段回填。
"""

from __future__ import annotations

import re
import unicodedata

_WS_RE = re.compile(r"\s+")

# 模型生成的 quote 归一化后至少 10 个字符，避免「甲方」「合同」这类短串绕过引用校验
MIN_QUOTE_CHARS = 10


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """返回 (归一化文本, 每个归一化字符对应的原文下标)。"""
    out: list[str] = []
    index_map: list[int] = []
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch):
            if c.isspace():
                continue
            for low in c.lower():
                if low.isspace():
                    continue
                out.append(low)
                index_map.append(i)
    return "".join(out), index_map


def normalize_text(text: str) -> str:
    """去空白 + 全半角统一 + 小写。"""
    return normalize_with_map(text)[0]


def verify_quote(quote: str, block_text: str, min_chars: int = MIN_QUOTE_CHARS) -> str | None:
    """在 block_text 中匹配 quote；成功返回原文真实片段，失败返回 None。"""
    if not quote or not block_text:
        return None
    norm_quote = normalize_text(quote)
    if len(norm_quote) < max(1, min_chars):
        return None
    norm_block, idx = normalize_with_map(block_text)
    pos = norm_block.find(norm_quote)
    if pos < 0:
        return None
    start = idx[pos]
    end = idx[pos + len(norm_quote) - 1] + 1
    return block_text[start:end].strip()


def find_quote_span(quote: str, block_text: str) -> tuple[int, int] | None:
    """返回 quote 在 block_text 中的原文下标区间 [start, end)。"""
    if not quote or not block_text:
        return None
    norm_quote = normalize_text(quote)
    if not norm_quote:
        return None
    norm_block, idx = normalize_with_map(block_text)
    pos = norm_block.find(norm_quote)
    if pos < 0:
        return None
    return idx[pos], idx[pos + len(norm_quote) - 1] + 1


def sentence_span_in_norm(norm: str, start: int, end: int) -> tuple[int, int]:
    """在归一化文本中，把 [start, end) 扩展到所在整句（按。;!? 分句）。"""
    left = 0
    for sep in "。;!?":
        i = norm.rfind(sep, 0, start)
        if i >= 0 and i + 1 > left:
            left = i + 1
    right = len(norm)
    probe = max(start, end - 1)
    for sep in "。;!?":
        i = norm.find(sep, probe)
        if i >= 0 and i + 1 < right:
            right = i + 1
    if right <= left:
        right = min(len(norm), max(end, left + 1))
    return left, right


def extract_quote_for_span(block_text: str, norm_start: int, norm_end: int) -> str:
    """把归一化下标 span 映射回原文片段（扩展为整句，最长约 300 字）。"""
    norm, idx = normalize_with_map(block_text)
    if not norm:
        return ""
    norm_start = max(0, min(norm_start, len(norm) - 1))
    norm_end = max(norm_start + 1, min(norm_end, len(norm)))
    s, e = sentence_span_in_norm(norm, norm_start, norm_end)
    orig_start = idx[s]
    orig_end = idx[e - 1] + 1
    snippet = block_text[orig_start:orig_end].strip()
    return snippet[:300]

    # 说明：这里在 norm 索引上没有二次映射，调用方只用于规则命中取句。


LEVEL_LABELS = {"high": "高", "medium": "中", "low": "低"}
LEVEL_ORDER = {"high": 0, "medium": 1, "low": 2}
LEVEL_ALIASES = {
    "高": "high",
    "high": "high",
    "严重": "high",
    "中": "medium",
    "medium": "medium",
    "中高": "high",
    "中风险": "medium",
    "低": "low",
    "low": "low",
    "轻微": "low",
}


def normalize_level(level: object) -> str:
    """把模型可能返回的中英文等级统一成 high / medium / low。"""
    if isinstance(level, str):
        key = level.strip().lower()
        if key in LEVEL_ALIASES:
            return LEVEL_ALIASES[key]
        if key in {"medium_high", "medium-high", "mid-high", "中高级"}:
            return "high"
    return "medium"
