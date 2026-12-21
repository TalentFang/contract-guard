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


# 通用规则与专属规则同 clause 实际 span 重叠时的让位映射（方案 §12.4）。
DEFER_TO: dict[str, frozenset[str]] = {
    "G01": frozenset({"B01", "F01", "F09", "G07", "L11"}),
    "G02": frozenset({"B04", "F03", "Z09"}),
    "G05": frozenset({"T06", "Z08"}),
    "Z11": frozenset({"Z02"}),
}


SCOPED_NEGATION_RULES = frozenset({"T03", "G02", "Z11", "Z15", "G09", "F01", "G01", "G05"})


def _is_negated(
    norm: str,
    sentence_span: tuple[int, int],
    negations: Sequence[re.Pattern],
    hit_span: tuple[int, int] | None = None,
    *,
    scoped: bool = False,
) -> bool:
    """否定仅在同一句、且与命中重叠或处于同一逗号分句时生效。

    避免“7日内可退费，超过7日不退”“默认勾选自动续费，取消后不再扣款”
    这类合法例外分句误压制同句的违规分句。
    """
    s, e = sentence_span
    if not scoped:
        return any(pat.search(norm, s, e) for pat in negations)
    rs, re_ = hit_span if hit_span is not None else (s, e)
    seg_l = max(norm.rfind(",", s, rs), norm.rfind("，", s, rs)) + 1
    seg_r = e
    for sep in (",", "，"):
        pos = norm.find(sep, re_, e)
        if pos >= 0:
            seg_r = min(seg_r, pos)
    for pat in negations:
        for match in pat.finditer(norm, s, e):
            overlaps = max(match.start(), rs) < min(match.end(), re_)
            same_segment = match.start() >= seg_l and match.end() <= seg_r
            if overlaps or same_segment:
                return True
    return False


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(text: str) -> float | None:
    """解析阿拉伯/中文数字（支持小数“点”与十百千万）。"""
    text = text.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    if "点" in text:
        whole, _, frac = text.partition("点")
        base = _cn_number(whole)
        if base is None:
            return None
        digits = "".join(str(_CN_DIGITS[c]) for c in frac if c in _CN_DIGITS)
        return float(f"{int(base)}.{digits}") if digits else base
    total = 0
    unit = 0
    num = 0
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    seen = False
    for ch in text:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            seen = True
        elif ch in units:
            u = units[ch]
            if u == 10000:
                total = (total + (num or (1 if not seen else 0))) * u
            else:
                total += (num or (1 if not seen else 0)) * u
            num = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return float(total + num)


_Z13_RATE_RE = re.compile(
    r"(?:(?P<num1>[0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*(?P<unit1>%|‰))"
    r"|(?:(?P<den>百|千|万)分之(?P<num2>[0-9零一二三四五六七八九十百千万点两]+))"
)
_Z13_FIXED_RE = re.compile(
    r"(?:每|按)(?:逾期)?(?:一)?(?:日|天)[^。]{0,16}?(?:加收|收取|计收|支付|计算|为|按)?[^。]{0,6}?"
    r"([0-9]+(?:\.[0-9]+)?)\s*元"
)
_Z13_MULT_RE = re.compile(
    r"(?:日租金|月租金|日租|月租|租金)\s*的?\s*"
    r"([0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*倍"
)
_Z13_RENT_RE = re.compile(r"(?:月租金|每月租金|租金|房租)[^。0-9]{0,8}([0-9]+(?:\.[0-9]+)?)\s*元")
_Z13_LEGAL_RE = re.compile(r"(?:LPR|贷款市场报价利率|全国银行间同业拆借中心|同业拆借中心)")


def _z13_rate_is_high(norm: str, sentence_span: tuple[int, int]) -> bool:
    """Z13 费率归一化后置判定：日>0.05%、月>1.5%、年>18% 才算高额。"""
    s, e = sentence_span
    text = norm[s:e]
    for m in _Z13_RATE_RE.finditer(text):
        if m.group("num1") is not None:
            num_text = m.group("num1")
            unit = m.group("unit1")
            num = _cn_number(num_text)
            if num is None:
                continue
            pct = num if unit == "%" else num / 10.0
        else:
            num = _cn_number(m.group("num2"))
            if num is None:
                continue
            den = m.group("den")
            pct = num if den == "百" else (num / 10.0 if den == "千" else num / 100.0)
        # 同句 LPR 表述只豁免该表达式本身
        before = text[max(0, m.start() - 18):m.start()]
        after = text[m.end():m.end() + 18]
        if _Z13_LEGAL_RE.search(before) or _Z13_LEGAL_RE.search(after):
            continue
        window_after = text[m.end():m.end() + 12]
        window_before = text[max(0, m.start() - 14):m.start()]
        period = ""
        for label, pat in (("day", r"(?:/|每|按)?\s*(?:日|天)"), ("month", r"(?:/|每|按)?\s*月"), ("year", r"(?:/|每|按)?\s*年")):
            if re.search(pat, window_after[:8]):
                period = label
                break
        if not period:
            nearest: tuple[int, str] | None = None
            for label, pat in (("year", r"年"), ("month", r"月"), ("day", r"(?:日|天)")):
                found = list(re.finditer(pat, window_before))
                if found and (nearest is None or found[-1].start() > nearest[0]):
                    nearest = (found[-1].start(), label)
            if nearest is not None:
                period = nearest[1]
        threshold = {"day": 0.05, "month": 1.5, "year": 18.0}.get(period or "month", 1.5)
        if pct > threshold + 1e-12:
            return True
    for m in _Z13_MULT_RE.finditer(text):
        num = _cn_number(m.group(1))
        if num is not None and num > 0:
            return True
    rent_match = _Z13_RENT_RE.search(text)
    base = float(rent_match.group(1)) if rent_match else None
    for m in _Z13_FIXED_RE.finditer(text):
        amount = float(m.group(1))
        after = text[m.end():m.end() + 18]
        capped = bool(re.search(r"(?:上限|最多|不超过|封顶)", after)) and not bool(
            re.search(r"(?:无上限|不设上限|不封顶|上不封顶)", after)
        )
        if capped:
            continue
        if base and base > 0:
            if amount / base > 0.0005 + 1e-12:
                return True
        else:
            ongoing = re.search(r"(?:累计|持续|直至|直到|无上限|不设上限|不封顶|上不封顶|长期)", text)
            if amount >= 50 and ongoing:
                return True
    return False


def _dedupe_overlapping_hits(hits: list[RuleHit]) -> list[RuleHit]:
    """通用规则向同 clause 且实际 span 重叠的专属规则让位。"""
    by_clause: dict[int, list[RuleHit]] = {}
    for h in hits:
        by_clause.setdefault(h.clause_idx, []).append(h)
    kept: list[RuleHit] = []
    for clause_hits in by_clause.values():
        drop: set[int] = set()
        for generic in clause_hits:
            targets = DEFER_TO.get(generic.rule.id)
            if not targets:
                continue
            for own in clause_hits:
                if own.rule.id not in targets:
                    continue
                if max(generic.norm_start, own.norm_start) < min(generic.norm_end, own.norm_end):
                    drop.add(id(generic))
                    break
        kept.extend(h for h in clause_hits if id(h) not in drop)
    return kept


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
                    if rule.id == "Z13":
                        if not _z13_rate_is_high(norm, (s, e)):
                            continue
                    elif _is_negated(
                        norm, (s, e), rule.compiled_negations, (m.start(), m.end()),
                        scoped=rule.id in SCOPED_NEGATION_RULES,
                    ):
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
    return _dedupe_overlapping_hits(hits)
