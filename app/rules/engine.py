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
    # 仅对列出的 negation 做逗号/分句作用域限定；其余 negation 保留既有整句语义。
    scoped_negations: list[str] = field(default_factory=list)
    explain: str = ""
    fix: str = ""
    # 编译后的正则（不参与序列化）
    compiled: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)
    compiled_negations: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)
    compiled_scoped_negations: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)
    compiled_unscoped_negations: list[re.Pattern] = field(default_factory=list, repr=False, compare=False)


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
        scoped_negations=list(raw.get("scoped_negations", [])),
        explain=str(raw.get("explain", "")),
        fix=str(raw.get("fix", "")),
    )
    try:
        for pattern in [*rule.patterns, *rule.negations]:
            validate_regex_safety(pattern, owner=f"规则 {rule.id}")
        if not set(rule.scoped_negations).issubset(set(rule.negations)):
            raise ValueError(f"规则 {rule.id} scoped_negations 必须来自 negations")
        rule.compiled = [re.compile(p, re.IGNORECASE) for p in rule.patterns]
        rule.compiled_negations = [re.compile(p, re.IGNORECASE) for p in rule.negations]
        if rule.id in SCOPED_NEGATION_RULES:
            scoped_raw = list(rule.negations)
            unscoped_raw: list[str] = []
        else:
            scoped_raw = list(rule.scoped_negations)
            scoped_set = set(scoped_raw)
            unscoped_raw = [p for p in rule.negations if p not in scoped_set]
        rule.compiled_scoped_negations = [re.compile(p, re.IGNORECASE) for p in scoped_raw]
        rule.compiled_unscoped_negations = [re.compile(p, re.IGNORECASE) for p in unscoped_raw]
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


SCOPED_NEGATION_RULES = frozenset({"T03", "G02", "Z11", "Z15", "G09", "F01", "G01", "G05", "F02"})

def _is_negated(
    norm: str,
    sentence_span: tuple[int, int],
    negations: Sequence[re.Pattern],
    hit_span: tuple[int, int] | None = None,
    *,
    scoped: bool = False,
    anchor_end: bool = False,
) -> bool:
    """否定仅在同一句、且与命中重叠或处于同一逗号分句时生效。

    避免“7日内可退费，超过7日不退”“默认勾选自动续费，取消后不再扣款”
    这类合法例外分句误压制同句的违规分句。
    """
    s, e = sentence_span
    if not scoped:
        return any(pat.search(norm, s, e) for pat in negations)
    hit_start, hit_end = hit_span if hit_span is not None else (s, e)
    separators = (",", "，", ";", "；")
    probe = max(hit_start, hit_end - 1) if anchor_end else hit_start
    seg_l = max([s - 1] + [norm.rfind(sep, s, probe) for sep in separators]) + 1
    seg_r = e
    for sep in separators:
        pos = norm.find(sep, hit_end, e)
        if pos >= 0:
            seg_r = min(seg_r, pos)
    overlap_l, overlap_r = (seg_l, seg_r) if anchor_end else (hit_start, hit_end)
    for pat in negations:
        for match in pat.finditer(norm, s, e):
            overlaps = max(match.start(), overlap_l) < min(match.end(), overlap_r)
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
    r"(?:每|按)(?:逾期)?(?:(?:一|1)?(?:个)?)?(?P<period>日|天|月|年)"
    r"[^。，,；;]{0,12}?(?:加收|收取|计收|支付|计算|为|按|罚)?[^。，,；;]{0,8}?"
    r"(?P<amount>[0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*元"
)
_Z13_MULT_RE = re.compile(
    r"(?:日租金|月租金|日租|月租|租金)\s*的?\s*"
    r"([0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*倍"
)
_Z13_RENT_RE = re.compile(
    r"(?:月租金|每月租金|月租|欠款|欠付租金|租金|房租)[^。0-9]{0,8}"
    r"([0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*元"
)
_Z13_LEGAL_RE = re.compile(r"(?:LPR|贷款市场报价利率|全国银行间同业拆借中心|同业拆借中心)", re.IGNORECASE)
_Z13_FEE_TOPIC_RE = re.compile(
    r"逾期|拖欠|迟延|延迟|欠租|欠缴|未按期|未按时|滞纳金|滞纳费|违约金|罚息|逾期利息|逾期付款|违约利率|超期"
)
_Z13_OVERDUE_TOPIC_RE = re.compile(r"逾期|拖欠|迟延|延迟|欠租|欠缴|未按期|未按时|超期")
_Z13_STRONG_FEE_TERM_RE = re.compile(r"滞纳金|滞纳费|罚息|逾期利息|逾期付款|逾期违约金|违约利率")
_Z13_BARE_VIOLATION_RE = re.compile(r"违约金")
_Z13_NON_OVERDUE_TERMINATION_RE = re.compile(
    r"提前(?:解除|解约|退租)|解除合同|提前退租|解约|退租"
)
_Z13_RECURRING_BARE_FEE_RE = re.compile(
    r"(?:每|按|以|/)?\s*(?:逾期)?\s*(?:一|1)?\s*(?:个)?\s*(?:日|天|月|年)\s*"
    r"(?:[0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*"
    r"(?:%|‰|千分之|百分之|万分之)"
)
_Z13_NON_FEE_PRICE_RE = re.compile(
    r"押金|物业|管理费|上涨|涨幅|服务费|停车费|水电费|保证金"
)
_Z13_NON_RENT_OVERDUE_RE = re.compile(
    r"(?:出租方|出租人|甲方|房东)[^。，,；;]{0,8}?"
    r"(?:逾期|迟延|延迟)[^。，,；;]{0,8}?"
    r"(?:交房|交付|退租|退款|维修|办证|交楼|退还)"
)
_Z13_EXPLICIT_RENT_OVERDUE_RE = re.compile(
    r"逾期付款|逾期支付租金|逾期支付房租|逾期付租|逾期交租|逾期交纳租金|逾期缴纳租金|"
    r"欠租|拖欠租金|欠付租金|欠缴租金|拒付租金|未按期支付租金|未按时支付租金|"
    r"未按期交租|未按时交租|"
    r"(?:承租人|乙方|租客)[^。，,；;]{0,8}?(?:逾期|拖欠|迟延|延迟|未按期|未按时|欠租)"
)
_Z13_CAP_RE = re.compile(
    r"(?:累计|合计|总额|最多|最高|上限|封顶|不超过|至多)[^。，,；;]{0,12}?"
    r"([0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*元"
)
_Z13_CAP_PERCENT_RE = re.compile(
    r"(?:(?P<cap_period>(?:每|按)?\s*(?:日|天|月|年)))?"
    r"[^。，,；;]{0,6}?(?:累计|合计|总额|最多|最高|上限|封顶|不超过|至多)[^。，,；;]{0,14}?"
    r"(?:(?:月租金|每月租金|月租|欠款|欠付租金|租金|房租)[^。，,；;0-9]{0,6})?"
    r"(?P<num>[0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百千万点两]+)\s*(?P<unit>%|‰)"
)
_Z13_UNCAPPED_RE = re.compile(r"无上限|不设上限|不封顶|上不封顶|无封顶")
_Z13_CAUSE_SUBJECT_RE = (
    r"(?:不可抗力|出租方|出租人|甲方|房东|银行系统)(?:原因|故障|系统|问题)?"
)
_Z13_CAUSE_RESULT_RE = (
    r"(?:承租人|乙方|租客)?[^。，,；;]{0,8}?"
    r"(?:逾期支付租金|逾期支付房租|逾期付款|逾期付租|逾期交租|逾期交纳租金|"
    r"迟延支付租金|迟延付款|(?:逾期|迟延|延迟)(?!交房|交付|退租|退款|维修|办证|交楼|退还))"
)
_Z13_CAUSE_EXEMPT_RE = re.compile(
    r"(?:(?:因|由于)\s*" + _Z13_CAUSE_SUBJECT_RE + r"|系\s*" + _Z13_CAUSE_SUBJECT_RE + r"|" + _Z13_CAUSE_SUBJECT_RE + r")"
    r"[^。，,；;]{0,12}?(?:导致|造成|致使|引起|所致|致)"
    r"[^。，,；;]{0,12}?" + _Z13_CAUSE_RESULT_RE
)
_Z13_TERMINATION_EXEMPT_RE = re.compile(
    r"(?:依法|合同)?解除[^。]{0,12}(?:后)?[^。]{0,12}(?:不再|无需|不)[^。]{0,12}(?:计收|收取|支付|计算)"
)
_Z13_FIXED_FEE_VERB_RE = re.compile(r"加收|收取|计收|计算|支付|罚|滞纳金|违约金|罚息|滞纳费")
_Z13_CAUSE_BREAK_RE = re.compile(
    r"但|另|其余|其余逾期|第二次逾期|再次逾期|二次逾期|其中|部分|除|超期后|超过.{0,4}(?:日|天|月|年)|[；;]"
    r"|(?:承租人|乙方|甲方|出租方)[^,，。；;]{0,8}?(?:逾期|拖欠|欠租|迟延|延迟)"
    r"|逾期付款|拖欠租金|欠付租金|欠租|迟延付款|延迟付款"
)
_Z13_EXPR_BREAK_RE = re.compile(r"另外|另|以及|同时|并且|或者|和|及|并|或|、")
_Z13_UPPER_BOUND_BEFORE_RE = re.compile(r"(?:不超过|不高于)[^。，,；;]{0,10}$")
_Z13_RATE_LEGAL_NEGATION_TOKENS = ("LPR", "贷款市场报价利率", "万分之", "不超过", "不高于")
_Z13_SEGMENT_SEPARATORS = "，,；;"
_Z13_RATE_THRESHOLDS = {"day": 0.05, "month": 1.5, "year": 18.0}
_Z13_FIXED_RATIO_THRESHOLDS = {"day": 0.0005, "month": 0.015, "year": 0.18}
_Z13_PERIOD_MAP = {"日": "day", "天": "day", "月": "month", "年": "year"}


def _z13_segments(text: str, start: int, end: int) -> tuple[int, int, str, str]:
    """返回命中所在分句边界、当前分句与前一相邻分句文本。"""
    seg_l = max(
        [text.rfind(sep, 0, start) for sep in _Z13_SEGMENT_SEPARATORS] + [-1]
    ) + 1
    next_positions = [
        pos for sep in _Z13_SEGMENT_SEPARATORS if (pos := text.find(sep, end)) >= 0
    ]
    seg_r = min(next_positions) if next_positions else len(text)
    current = text[seg_l:seg_r]
    prev_l = max(
        [text.rfind(sep, 0, max(0, seg_l - 1)) for sep in _Z13_SEGMENT_SEPARATORS] + [-1]
    ) + 1
    prev_text = text[prev_l:seg_l - 1] if seg_l > 0 else ""
    return seg_l, seg_r, current, prev_text


def _z13_has_fee_context(text: str, start: int, end: int) -> tuple[bool, int, int, str]:
    """费率/固定额必须与逾期、滞纳金、违约金等费用语境绑定，排除押金/物业费等价格。"""
    seg_l, seg_r, current, prev_text = _z13_segments(text, start, end)
    # 出租方/甲方逾期交房、退款、维修等属于非付租逾期；仅在当前分句另有
    # 明确承租人/乙方逾期付款表述或费用本身为逾期付款违约金时才进入 Z13。
    non_rent_overdue = bool(
        _Z13_NON_RENT_OVERDUE_RE.search(current)
        or _Z13_NON_RENT_OVERDUE_RE.search(prev_text)
    )
    if non_rent_overdue and not _Z13_EXPLICIT_RENT_OVERDUE_RE.search(current):
        return False, seg_l, seg_r, current
    if _Z13_OVERDUE_TOPIC_RE.search(current) or _Z13_STRONG_FEE_TERM_RE.search(current):
        return True, seg_l, seg_r, current
    if _Z13_NON_FEE_PRICE_RE.search(current):
        return False, seg_l, seg_r, current
    prev_overdue = bool(
        _Z13_OVERDUE_TOPIC_RE.search(prev_text) or _Z13_STRONG_FEE_TERM_RE.search(prev_text)
    )
    if _Z13_BARE_VIOLATION_RE.search(current):
        # 裸“违约金”必须绑定逾期/欠租等上下文；提前解除、押金转违约金等非逾期
        # 费用不得仅凭“违约金”三字触发 Z13。日/月直接费率属明确逾期费用写法。
        if _Z13_NON_OVERDUE_TERMINATION_RE.search(current) or _Z13_NON_OVERDUE_TERMINATION_RE.search(prev_text):
            return False, seg_l, seg_r, current
        if prev_overdue:
            return True, seg_l, seg_r, current
        if _Z13_RECURRING_BARE_FEE_RE.search(current):
            return True, seg_l, seg_r, current
        return False, seg_l, seg_r, current
    if prev_overdue:
        return True, seg_l, seg_r, current
    return False, seg_l, seg_r, current


def _z13_expression_bounds(text: str, seg_l: int, seg_r: int, start: int, end: int) -> tuple[int, int]:
    """返回当前费率表达式自身的边界；和/另/或等连接词切分同分句中的多表达式。"""
    left = seg_l
    for m in _Z13_EXPR_BREAK_RE.finditer(text, seg_l, start):
        left = m.end()
    nxt = _Z13_EXPR_BREAK_RE.search(text, end, seg_r)
    right = nxt.start() if nxt else seg_r
    return left, right


def _z13_cap_in_fee_scope(text: str, pattern: re.Pattern, fixed_seg_l: int, fixed_seg_r: int) -> re.Match | None:
    """封顶只能绑定当前费用表达式，不能拿物业费/押金/租金等无关封顶压低罚金。"""
    for m in pattern.finditer(text):
        cap_l, cap_r, current, _ = _z13_segments(text, m.start(), m.end())
        if _Z13_NON_FEE_PRICE_RE.search(current):
            continue
        prefix = text[cap_l:m.start()]
        if _Z13_NON_FEE_PRICE_RE.search(prefix):
            continue
        if re.search(r"(?:租金|房租)", prefix) and not re.search(
            r"逾期|违约金|滞纳金|滞纳费|罚息|逾期利息|加收|罚", prefix
        ):
            continue
        # 只接受当前罚金分句、相邻分句，或与当前罚金分句直接相邻的续写封顶分句。
        if cap_l <= fixed_seg_r and cap_r >= fixed_seg_l:
            return m
        gap_l, gap_r = (fixed_seg_r, cap_l) if cap_l > fixed_seg_r else (cap_r, fixed_seg_l)
        between = text[gap_l:gap_r]
        if between.count(",") + between.count("，") + between.count(";") + between.count("；") <= 1:
            return m
    return None


def _z13_lpr_in_expression(text: str, seg_l: int, seg_r: int, start: int, end: int) -> bool:
    """LPR 合法表述仅豁免所在费率表达式，不压同分句/同句其它高率表达式。"""
    left, right = _z13_expression_bounds(text, seg_l, seg_r, start, end)
    return bool(_Z13_LEGAL_RE.search(text[left:right]))


def _z13_upper_bound_in_expression(text: str, seg_l: int, start: int) -> bool:
    """“不超过/不高于”仅豁免其直接修饰的那一个费率表达式。"""
    left, _ = _z13_expression_bounds(text, seg_l, len(text), start, start)
    return bool(_Z13_UPPER_BOUND_BEFORE_RE.search(text[left:start]))


def _z13_context_negations(rule: Rule) -> list[re.Pattern]:
    """Z13 的 LPR/万分之/封顶类费率表达由逐表达式判定处理，避免整分句误压高率。"""
    return [
        pat for pat in rule.compiled_negations
        if not any(token in pat.pattern for token in _Z13_RATE_LEGAL_NEGATION_TOKENS)
    ]


def _z13_rate_period(before: str, after: str) -> str | None:
    """识别与费率紧邻的日/月/年周期；未知周期返回 None（不得默认套月阈值）。"""
    after_stripped = after.lstrip()
    match_after = re.match(r"^(?:/|每|按)?\s*(日|天|月|年)", after_stripped)
    if match_after:
        return _Z13_PERIOD_MAP[match_after.group(1)]
    before_matches: list[tuple[int, str]] = []
    period_patterns = (
        ("day", r"(?:每|按|以|/)\s*(?:逾期)?\s*(?:一|1)?\s*(?:个)?\s*(?:日|天)|(?:日|天)\s*(?:利率|费率|利息|息)|(?:日|天)\s*$"),
        ("month", r"(?:每|按|以|/)\s*(?:逾期)?\s*(?:一|1)?\s*(?:个)?\s*月|月\s*(?:利率|费率|利息|息)|月\s*$"),
        ("year", r"(?:每|按|以|/)\s*(?:逾期)?\s*(?:一|1)?\s*(?:个)?\s*年|年\s*(?:利率|费率|利息|息)|年\s*$"),
    )
    for label, pattern in period_patterns:
        for m in re.finditer(pattern, before):
            before_matches.append((m.end(), label))
    if not before_matches:
        return None
    before_matches.sort(key=lambda item: item[0])
    return before_matches[-1][1]


def _z13_rate_is_high(norm: str, sentence_span: tuple[int, int]) -> bool:
    """Z13 费率归一化后置判定：仅对与逾期费用绑定的表达式按周期阈值比较。

    - 日 > 0.05%、月 > 1.5%、年 > 18%（等号安全）；未知周期不触发；
    - LPR 合法表述仅豁免所在表达式；同句其它高率仍触发；
    - 固定金额有租金基数时按日/月/年比例判定（有封顶且累计未超过阈值不触发）；
      无基数时仅按日 ≥50 元且无上限判定。
    """
    s, e = sentence_span
    text = norm[s:e]
    for m in _Z13_RATE_RE.finditer(text):
        ctx_ok, seg_l, seg_r, _ = _z13_has_fee_context(text, m.start(), m.end())
        if not ctx_ok:
            continue
        if _z13_lpr_in_expression(text, seg_l, seg_r, m.start(), m.end()):
            continue
        if _z13_upper_bound_in_expression(text, seg_l, m.start()):
            continue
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
        before = text[max(seg_l, m.start() - 16):m.start()]
        after = text[m.end():min(seg_r, m.end() + 12)]
        period = _z13_rate_period(before, after)
        if period is None:
            continue
        if pct > _Z13_RATE_THRESHOLDS[period] + 1e-12:
            return True

    for m in _Z13_MULT_RE.finditer(text):
        ctx_ok, seg_l, seg_r, _ = _z13_has_fee_context(text, m.start(), m.end())
        if not ctx_ok:
            continue
        if _z13_lpr_in_expression(text, seg_l, seg_r, m.start(), m.end()):
            continue
        if _z13_upper_bound_in_expression(text, seg_l, m.start()):
            continue
        num = _cn_number(m.group(1))
        if num is not None and num > 0:
            return True

    rent_match = _Z13_RENT_RE.search(text)
    base = _cn_number(rent_match.group(1)) if rent_match else None
    if base is not None and base <= 0:
        base = None
    for m in _Z13_FIXED_RE.finditer(text):
        ctx_ok, seg_l, seg_r, current = _z13_has_fee_context(text, m.start(), m.end())
        if not ctx_ok:
            # 有明确租金基数的加收固定金额（如“每月加收500元，月租金1000元”）
            # 在无押金/物业费等非费用价格词且含加收/违约金词时可作为候选；
            # 纯租金表达（“每月租金1000元”）不作为费用。
            if (
                base is None
                or _Z13_NON_FEE_PRICE_RE.search(current)
                or not _Z13_FIXED_FEE_VERB_RE.search(m.group(0))
            ):
                continue
        if _z13_lpr_in_expression(text, seg_l, seg_r, m.start(), m.end()):
            continue
        if _z13_upper_bound_in_expression(text, seg_l, m.start()):
            continue
        amount = _cn_number(m.group("amount"))
        if amount is None or amount <= 0:
            continue
        period = _Z13_PERIOD_MAP.get(m.group("period"))
        if period is None:
            continue
        cap_match = _z13_cap_in_fee_scope(text, _Z13_CAP_RE, seg_l, seg_r)
        cap_amount = _cn_number(cap_match.group(1)) if cap_match else None
        pct_cap_match = _z13_cap_in_fee_scope(text, _Z13_CAP_PERCENT_RE, seg_l, seg_r)
        explicit_uncapped = bool(_Z13_UNCAPPED_RE.search(text))
        if base:
            ratio = amount / base
            # 有封顶且封顶相对基数未超过对应周期上限时按低额处理。
            if not explicit_uncapped:
                if pct_cap_match is not None:
                    cap_num = _cn_number(pct_cap_match.group("num"))
                    if cap_num is not None:
                        cap_ratio = cap_num / 100.0 if pct_cap_match.group("unit") == "%" else cap_num / 1000.0
                        cap_period_raw = pct_cap_match.group("cap_period") or ""
                        cap_period = next(
                            (_Z13_PERIOD_MAP[ch] for ch in cap_period_raw if ch in _Z13_PERIOD_MAP),
                            None,
                        )
                        if cap_period is None:
                            cap_after = text[pct_cap_match.end():pct_cap_match.end() + 12]
                            cap_period = _z13_rate_period("", cap_after)
                        threshold = (
                            _Z13_FIXED_RATIO_THRESHOLDS[cap_period]
                            if cap_period in _Z13_FIXED_RATIO_THRESHOLDS else 0.18
                        )
                        if cap_ratio <= threshold + 1e-12:
                            continue
                elif cap_amount is not None and cap_amount / base <= 0.18 + 1e-12:
                    continue
            if ratio > _Z13_FIXED_RATIO_THRESHOLDS[period] + 1e-12:
                return True
        else:
            # 无基数：仅明确按日/每日的固定金额达到 50 元/日工程阈值且无上限才触发。
            if period != "day":
                continue
            if amount < 50:
                continue
            if (cap_match is not None or pct_cap_match is not None) and not explicit_uncapped:
                continue
            if period == "day" and amount >= 50:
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
                    hit_start, hit_end = m.start(), m.end()
                    s, e = sentence_span_in_norm(norm, hit_start, hit_end)
                    if rule.id == "Z13":
                        if not _z13_rate_is_high(norm, (s, e)):
                            continue
                        if _is_negated(
                            norm, (s, e), _z13_context_negations(rule), (hit_start, hit_end),
                            scoped=True,
                        ):
                            continue
                        # 条件/责任原因（不可抗力、出租方/银行系统原因）与解除后免责
                        # 仅豁免明确因果连接且仍属同一逾期事件的结果分句。
                        cause = _Z13_CAUSE_EXEMPT_RE.search(norm, s, e)
                        if cause and cause.start() <= hit_start:
                            between = norm[cause.end():hit_start] if cause.end() <= hit_start else ""
                            extra_clause = sum(between.count(sep) for sep in ",，") > 1
                            if not extra_clause and not _Z13_CAUSE_BREAK_RE.search(between):
                                continue
                        if _Z13_TERMINATION_EXEMPT_RE.search(norm, s, e):
                            continue
                    elif any(
                        pat.search(norm, s, e) for pat in rule.compiled_unscoped_negations
                    ) or _is_negated(
                        norm, (s, e), rule.compiled_scoped_negations, (hit_start, hit_end),
                        scoped=True,
                        anchor_end=bool(rule.scoped_negations) and rule.id not in SCOPED_NEGATION_RULES,
                    ):
                        continue
                    quote = extract_quote_for_span(clause.text, hit_start, hit_end)
                    if not quote:
                        continue
                    hits.append(
                        RuleHit(
                            rule=rule,
                            clause_idx=clause.idx,
                            page_no=clause.page_no,
                            norm_start=hit_start,
                            norm_end=hit_end,
                            quote=quote,
                        )
                    )
                    accepted = True
                    break
                if accepted:
                    break
    return _dedupe_overlapping_hits(hits)
