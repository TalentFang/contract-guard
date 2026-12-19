"""文本归一化与引用校验单元测试。"""

from __future__ import annotations

from app.normalize import (
    extract_quote_for_span,
    find_quote_span,
    normalize_level,
    normalize_text,
    normalize_with_map,
    verify_quote,
)


def test_normalize_text_removes_whitespace_and_width():
    assert normalize_text(" 甲方，乙方\tＡＢＣ１２３　") == "甲方,乙方abc123"
    assert normalize_text("") == ""
    assert normalize_text(" \n\t ") == ""


def test_normalize_with_map_maps_back_to_original_index():
    text = "甲 方，乙 方"
    norm, idx = normalize_with_map(text)
    assert norm == "甲方,乙方"
    assert len(idx) == len(norm)
    # 第一个字符「甲」对应原文 0；逗号来自原文 3；末尾「方」来自原文 6
    assert idx[0] == 0
    assert idx[2] == 3
    assert idx[-1] == 6


def test_verify_quote_ignores_spaces_width_and_case():
    block = "第一条 甲方应于每月 5 日前支付租金人民币 3000 元（含税）。"
    quote = "甲方应于每月5日前支付租金人民币3000元(含税)"
    got = verify_quote(quote, block)
    assert got is not None
    assert got.startswith("甲方应于每月")
    assert "3000" in got
    assert "3000 元" in got  # 返回原文真实片段（保留原文空格）
    assert normalize_text(got) == normalize_text(quote)


def test_verify_quote_rejects_hallucination_and_tiny_quote():
    block = "第二条 租赁期满后押金不予退还。"
    assert verify_quote("甲方可以单方面随时涨租50%", block) is None
    assert verify_quote("", block) is None
    assert verify_quote("。", block) is None
    # 归一化后不足 10 字（如「甲方」「押金不予退还」）一律拒绝
    assert verify_quote("甲方", block) is None
    assert verify_quote("押金不予退还", block) is None
    assert verify_quote("押金不予退还", "") is None
    assert verify_quote("租赁期满后押金不予退还", block) is not None


def test_find_quote_span_and_extract_sentence():
    block = "第一条 租赁期限一年。第二条 租赁期满后押金不予退还。第三条 争议由甲方所在地法院管辖。"
    span = find_quote_span("押金不予退还", block)
    assert span is not None
    s, e = span
    assert block[s:e] == "押金不予退还"
    assert find_quote_span("不存在的条款", block) is None

    norm = normalize_text(block)
    pos = norm.index(normalize_text("押金不予退还"))
    snippet = extract_quote_for_span(block, pos, pos + len(normalize_text("押金不予退还")))
    assert "租赁期满后押金不予退还" in snippet
    assert "第二条" in snippet


def test_normalize_level_aliases():
    assert normalize_level("高") == "high"
    assert normalize_level("HIGH") == "high"
    assert normalize_level("中高") == "high"
    assert normalize_level("medium-high") == "high"
    assert normalize_level("中") == "medium"
    assert normalize_level("低") == "low"
    assert normalize_level(None) == "medium"
    assert normalize_level("未知等级") == "medium"
