"""条款切分：按页保留页码，把页面文本切成便于规则/模型处理的条款块。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .parse import PageText

MAX_CLAUSE_CHARS = 400

_SENT_END = re.compile(r"(?<=[。；;！？!?])")
_NUM_HEAD = re.compile(
    r"^\s*(第[一二三四五六七八九十百千0-9]+条|[（(]?[一二三四五六七八九十0-9]+[）)、.．]|\d+\.\d+)"
)
_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


@dataclass
class Clause:
    idx: int  # 全局条款序号（0-based）
    page_no: int  # 1-based 页码（仅来自解析层）
    text: str


def _clean(text: str) -> str:
    text = text.replace("\u3000", " ").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    # 去掉 PDF 中文逐字间距造成的多余空格
    text = _CJK_SPACE.sub("", text)
    return text


def _lines_to_paragraphs(text: str) -> list[str]:
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    paragraphs: list[str] = []
    buf = ""
    for line in lines:
        if not line:
            if buf:
                paragraphs.append(buf)
                buf = ""
            continue
        if not buf:
            buf = line
        elif _NUM_HEAD.match(line) or re.search(r"[。；;！？!?]$", buf):
            paragraphs.append(buf)
            buf = line
        else:
            # 行内换行：中文直接拼接
            buf = buf + line
    if buf:
        paragraphs.append(buf)
    return paragraphs


def _cut_long(piece: str, limit: int = MAX_CLAUSE_CHARS) -> list[str]:
    out: list[str] = []
    rest = piece
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind("，"), window.rfind(","), window.rfind("、"), window.rfind("："))
        if cut < int(limit * 0.5):
            cut = limit - 1
        out.append(rest[: cut + 1].strip())
        rest = rest[cut + 1 :].strip()
    if rest:
        out.append(rest)
    return out


def _split_paragraph(paragraph: str) -> list[str]:
    paragraph = paragraph.strip()
    if not paragraph:
        return []
    if len(paragraph) <= 80:
        return [paragraph]
    parts = [p.strip() for p in _SENT_END.split(paragraph) if p and p.strip()]
    merged: list[str] = []
    for part in parts:
        # 极短片段并入相邻句，避免"第一条"之类碎片单独成条
        if merged and len(part) < 6:
            merged[-1] = merged[-1] + part
        elif merged and len(merged[-1]) < 6:
            merged[-1] = merged[-1] + part
        else:
            merged.append(part)
    out: list[str] = []
    for item in merged:
        out.extend(_cut_long(item))
    return out


def split_clauses(pages: Sequence[PageText]) -> list[Clause]:
    """把按页文本切成条款块，每块保留来源页码。"""
    clauses: list[Clause] = []
    idx = 0
    for page in pages:
        cleaned_page = page.text.replace("\r\n", "\n").replace("\r", "\n")
        for paragraph in _lines_to_paragraphs(cleaned_page):
            for piece in _split_paragraph(_clean(paragraph)):
                cleaned = piece.strip()
                if len(cleaned) < 2:
                    continue
                clauses.append(Clause(idx=idx, page_no=page.page_no, text=cleaned))
                idx += 1
    return clauses
