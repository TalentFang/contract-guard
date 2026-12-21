"""风险规则库：加载 JSON 规则、场景识别、正则匹配与否定语境排除。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from ..normalize import extract_quote_for_span, normalize_text, sentence_span_in_norm
from ..split import Clause
from .safety import RegexSafetyError, validate_regex_safety

RULES_PATH = Path(__file__).with_name("rules.json")

# 场景关键词（按命中次数打分，取最高；0 分归「通用」）
SCENARIO_KEYWORDS: list[tuple[str, list[str]]] = [
    ("租房", ["租赁", "房租", "租金", "出租方", "承租方", "房东", "租客", "押金", "房屋", "承租", "出租"]),
    ("劳动", ["劳动合同", "用人单位", "劳动者", "试用期", "工资", "社保", "加班", "竞业限制", "解除劳动合同", "入职", "岗位"]),
    ("保险", ["保险", "投保人", "被保险人", "保险金", "保额", "免责", "理赔", "保费", "保单"]),
    ("培训贷", ["培训", "课程", "学费", "考证", "包过", "就业", "讲师", "上课", "分期", "退费"]),
    ("健身/预付", ["健身", "健身房", "年卡", "会员卡", "私教", "会籍", "游泳", "瑜伽", "预付卡", "健身卡"]),
]


@dataclass
class Rule:
    id: str
    scenario: str
    title: str
    severity: str  # high | medium | low
    level_raw: str
    keywords: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    negations: list[str] = field(default_factory=list)
    explain: str = ""
    fix: str = ""
    # 编译后的正则（不参与序列化）
    compiled: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)
    compiled_negations: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)


@dataclass
class RuleHit:
    rule: Rule
    clause_idx: int
    page_no: int
    norm_start: int
    norm_end: int
    quote: str


def _compile_rule(raw: dict) -> Rule:
    rule = Rule(
        id=str(raw["id"]),
        scenario=str(raw.get("scenario", "通用")),
        title=str(raw["title"]),
        severity=str(raw.get("severity", "medium")),
        level_raw=str(raw.get("level_raw", "")),
        keywords=list(raw.get("keywords", [])),
        patterns=list(raw.get("patterns", [])),
        negations=list(raw.get("negations", [])),
        explain=str(raw.get("explain", "")),
        fix=str(raw.get("fix", "")),
    )
    try:
        for pattern in [*rule.patterns, *rule.negations]:
            validate_regex_safety(pattern, owner=f"规则 {rule.id}")
        rule.compiled = [re.compile(p, re.IGNORECASE) for p in rule.patterns]
        rule.compiled_negations = [re.compile(p, re.IGNORECASE) for p in rule.negations]
    except (re.error, RegexSafetyError) as exc:  # 规则 JSON 写错/过危险时尽早暴露
        raise ValueError(f"规则 {rule.id} 正则错误: {exc}") from exc
    return rule


@lru_cache(maxsize=8)
def _load_rules_cached(path_str: str) -> tuple[Rule, ...]:
    data = json.loads(Path(path_str).read_text(encoding="utf-8"))
    raw_rules = data.get("rules", data) if isinstance(data, dict) else data
    rules = tuple(_compile_rule(r) for r in raw_rules)
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise ValueError("规则 id 存在重复")
    return rules


def load_rules(path: str | Path | None = None) -> list[Rule]:
    """读取并缓存规则库（每次返回副本列表，避免调用方修改缓存）。"""
    return list(_load_rules_cached(str(path or RULES_PATH)))


def rules_by_id(rules: Iterable[Rule]) -> dict[str, Rule]:
    return {r.id: r for r in rules}


def detect_scenario(clauses: Sequence[Clause]) -> str:
    """按场景关键词出现次数识别合同类型；无命中返回「通用」。"""
    text = normalize_text("\n".join(c.text for c in clauses))
    best = "通用"
    best_score = 0
    for scenario, words in SCENARIO_KEYWORDS:
        score = sum(text.count(normalize_text(w)) for w in words)
        if score > best_score:
            best = scenario
            best_score = score
    return best


def _is_negated(norm: str, sentence_span: tuple[int, int], negations: Sequence[re.Pattern]) -> bool:
    s, e = sentence_span
    for pat in negations:
        if pat.search(norm, s, e):
            return True
    return False


def match_rules(
    clauses: Sequence[Clause],
    scenario: str | None = None,
    rules: Sequence[Rule] | None = None,
) -> list[RuleHit]:
    """对每条条款跑当前场景规则 + 通用规则，返回全部命中（含否定语境排除）。"""
    rules = list(rules) if rules is not None else load_rules()
    scenario = scenario or detect_scenario(clauses)
    active = [r for r in rules if r.scenario == scenario or r.scenario == "通用"]
    hits: list[RuleHit] = []
    for clause in clauses:
        norm = normalize_text(clause.text)
        if not norm:
            continue
        for rule in active:
            accepted = False
            for pat in rule.compiled:
                for m in pat.finditer(norm):
                    s, e = sentence_span_in_norm(norm, m.start(), m.end())
                    if _is_negated(norm, (s, e), rule.compiled_negations):
                        continue
                    quote = extract_quote_for_span(clause.text, m.start(), m.end())
                    if not quote:
                        continue
                    hits.append(
                        RuleHit(
                            rule=rule,
                            clause_idx=clause.idx,
                            page_no=clause.page_no,
                            norm_start=m.start(),
                            norm_end=m.end(),
                            quote=quote,
                        )
                    )
                    accepted = True
                    break
                if accepted:
                    break
    return hits
