"""规则正则静态安全校验（M2 P1 门禁）。

禁止三类易导致灾难性回溯或难以审计的正则构造：
1. 回溯引用（``\\1`` / ``(?P=name)``）；
2. 嵌套无界量词（如 ``(a+)+``、``(a*)*``、``(a+){2,}``）；
3. 无界量词包裹的可空或首字符重叠交替（如 ``(?:a|aa)+``、``(?:foo|foobar)+``）。

校验基于 Python 3.11 标准库 ``re._parser`` 的解析树，只做保守静态拒绝；
通过校验不代表正则一定线性，仍由规则安全基准的硬超时门禁兜底。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

try:  # Python 3.11+
    from re import _constants as _sre
    from re import _parser as _sre_parse
except ImportError:  # pragma: no cover - 兼容旧解释器
    import sre_constants as _sre  # type: ignore[no-redef]
    import sre_parse as _sre_parse  # type: ignore[no-redef]


class RegexSafetyError(ValueError):
    """规则正则违反静态安全禁令。"""


_REPEAT_OPS = {
    _sre.MAX_REPEAT,
    _sre.MIN_REPEAT,
}
if hasattr(_sre, "POSSESSIVE_REPEAT"):  # Python 3.11+
    _REPEAT_OPS.add(_sre.POSSESSIVE_REPEAT)
_UNBOUNDED = _sre.MAXREPEAT
_BACKREF_OPS = {
    _sre.GROUPREF,
    _sre.GROUPREF_EXISTS,
}
_ZERO_WIDTH_OPS = {
    _sre.AT,
    _sre.ASSERT,
    _sre.ASSERT_NOT,
}
# lookaround（前瞻/后顾）默认禁止，仅允许显式审计过的例外。
LOOKAROUND_EXCEPTIONS: dict[str, str] = {
    r"(?<!不)保证续保": "规则 B03：定长否定后顾，仅排除“不保证续保”，已审计",
}


def _iter_ops(sub: Iterable[tuple[Any, Any]]) -> Iterable[tuple[Any, Any]]:
    for op, av in sub:
        yield op, av


def _subparts(op: Any, av: Any) -> Iterable[Any]:
    """返回某个 token 内部的子 SubPattern（可能为 list）。"""
    if op == _sre.SUBPATTERN:
        yield av[3]
    elif op in _REPEAT_OPS:
        yield av[2]
    elif op == _sre.BRANCH:
        for branch in av[1]:
            yield branch
    elif op in (_sre.ASSERT, _sre.ASSERT_NOT):
        yield av[1]
    elif op == _sre.GROUPREF_EXISTS:
        if av[1] is not None:
            yield av[1]
        if av[2] is not None:
            yield av[2]


def _contains_backref(sub: Iterable[tuple[Any, Any]]) -> bool:
    for op, av in _iter_ops(sub):
        if op in _BACKREF_OPS:
            return True
        if any(_contains_backref(child) for child in _subparts(op, av)):
            return True
    return False


def _contains_unbounded_repeat(sub: Iterable[tuple[Any, Any]]) -> bool:
    for op, av in _iter_ops(sub):
        if op in _REPEAT_OPS and av[1] == _UNBOUNDED:
            return True
        if any(_contains_unbounded_repeat(child) for child in _subparts(op, av)):
            return True
    return False


def _nullable(sub: Iterable[tuple[Any, Any]]) -> bool:
    """SubPattern 是否可匹配空串。"""
    tokens = list(_iter_ops(sub))
    for idx, (op, av) in enumerate(tokens):
        if op in (_sre.LITERAL, _sre.NOT_LITERAL, _sre.ANY, _sre.IN, _sre.CATEGORY):
            return False
        if op in _REPEAT_OPS:
            min_count = av[0]
            if min_count == 0:
                continue
            return _nullable(av[2])
        if op == _sre.SUBPATTERN:
            if _nullable(av[3]):
                continue
            return False
        if op == _sre.BRANCH:
            branches = av[1]
            if any(_nullable(br) for br in branches):
                # 或分支中有一条可空：若后面还有 token，继续看后续；否则整体可空
                if not _nullable(tokens[idx + 1 :]):
                    return False
                continue
            return False
        if op in _ZERO_WIDTH_OPS:
            continue
        if op in _BACKREF_OPS:
            # 引用是否可空取决于分组，保守视作不可空（引用的分组一般为非空）
            return False
        # 未知 token 保守视为可空
        continue
    return True


def _first_atoms(sub: Iterable[tuple[Any, Any]]) -> set[Any] | None:
    """返回可匹配首字符的抽象集合；None 表示无法精确判断（保守按重叠处理）。"""
    tokens = list(_iter_ops(sub))
    chars: set[Any] = set()
    for op, av in tokens:
        if op == _sre.LITERAL:
            chars.add(("char", chr(av)))
            return chars
        if op == _sre.NOT_LITERAL:
            # 取反字符类：保守返回未知
            return None
        if op == _sre.ANY:
            return None
        if op == _sre.CATEGORY:
            return None
        if op == _sre.IN:
            items: set[Any] = set()
            for iop, iav in av:
                if iop == _sre.LITERAL:
                    items.add(("char", chr(iav)))
                elif iop == _sre.RANGE:
                    lo, hi = iav
                    # 范围展开上限，避免超大字符集占用内存
                    if hi - lo > 1024:
                        for ch in range(lo, lo + 1024):
                            items.add(("char", chr(ch)))
                    else:
                        for code in range(lo, hi + 1):
                            items.add(("char", chr(code)))
                else:
                    return None
            return items
        if op == _sre.SUBPATTERN:
            inner = _first_atoms(av[3])
            if inner is None:
                return None
            chars |= inner
            if _nullable(av[3]):
                continue
            return chars
        if op in _ZERO_WIDTH_OPS:
            continue
        if op in _REPEAT_OPS:
            inner = _first_atoms(av[2])
            if inner is None:
                return None
            chars |= inner
            if av[0] == 0:
                continue
            return chars
        if op == _sre.BRANCH:
            union: set[Any] = set()
            for br in av[1]:
                inner = _first_atoms(br)
                if inner is None:
                    return None
                union |= inner
                if _nullable(br):
                    continue
            if union:
                chars |= union
                return chars
            continue
        return None
    return chars or None


def _branch_overlaps(av: Any) -> bool:
    branches = av[1]
    if len(branches) < 2:
        return False
    if any(_nullable(br) for br in branches):
        # 有分支匹配空串，与任何其他分支都构成重叠/空循环
        return True
    first_sets: list[set[Any] | None] = []
    for br in branches:
        firsts = _first_atoms(br)
        if firsts is None:
            return True
        first_sets.append(firsts)
    for i in range(len(first_sets)):
        for j in range(i + 1, len(first_sets)):
            if first_sets[i] & first_sets[j]:  # type: ignore[operator]
                return True
    return False


def _has_overlapping_branch(sub: Iterable[tuple[Any, Any]]) -> bool:
    for op, av in _iter_ops(sub):
        if op == _sre.BRANCH and _branch_overlaps(av):
            return True
        if any(_has_overlapping_branch(child) for child in _subparts(op, av)):
            return True
    return False


def _contains_lookaround(sub: Iterable[tuple[Any, Any]]) -> bool:
    for op, av in _iter_ops(sub):
        if op in (_sre.ASSERT, _sre.ASSERT_NOT):
            return True
        if any(_contains_lookaround(child) for child in _subparts(op, av)):
            return True
    return False


def _is_broad_single_atom(body: Any) -> bool:
    """判断重复主体是否是单个“宽字符”原子（. / \w / 字符类等）。"""
    tokens = [(op, av) for op, av in _iter_ops(body) if op != _sre.AT]
    if len(tokens) != 1:
        return False
    op, av = tokens[0]
    if op in (_sre.ANY, _sre.CATEGORY, _sre.NOT_LITERAL):
        return True
    if op == _sre.IN:
        return any(iop == _sre.NEGATE for iop, _iav in av)
    if op == _sre.SUBPATTERN:
        return _is_broad_single_atom(av[3])
    return False


def _contains_overlap_repeat(sub: Iterable[tuple[Any, Any]]) -> bool:
    for op, av in _iter_ops(sub):
        if op in _REPEAT_OPS:
            max_repeat = av[1]
            if max_repeat == _UNBOUNDED or (
                isinstance(max_repeat, int) and max_repeat >= 2
            ):
                return True
        if any(_contains_overlap_repeat(child) for child in _subparts(op, av)):
            return True
    return False


def _has_wildcard_then_overlap_repeat(sub: Iterable[tuple[Any, Any]]) -> bool:
    """禁 `.*`/`.+` 等无界宽通配后接可重叠重复（如 `.*a+`、`.*(?:ab)+`）。"""
    tokens = list(_iter_ops(sub))
    for idx, (op, av) in enumerate(tokens):
        if op not in _REPEAT_OPS or av[1] != _UNBOUNDED:
            continue
        if not _is_broad_single_atom(av[2]):
            continue
        for later_op, later_av in tokens[idx + 1 :]:
            if later_op in _REPEAT_OPS:
                if _contains_overlap_repeat([(later_op, later_av)]):
                    return True
            elif any(
                _contains_overlap_repeat(child) for child in _subparts(later_op, later_av)
            ):
                return True
    return False


def regex_safety_issues(pattern: str) -> list[str]:
    """返回正则违反静态安全禁令的原因列表（空列表表示通过）。"""
    if not isinstance(pattern, str) or not pattern.strip():
        return ["正则为空"]
    try:
        parsed = _sre_parse.parse(pattern, re.IGNORECASE)
    except re.error as exc:
        return [f"正则无法解析: {exc}"]
    issues: list[str] = []
    if _contains_backref(parsed):
        issues.append("禁止回溯引用")
    if _contains_lookaround(parsed) and pattern not in LOOKAROUND_EXCEPTIONS:
        issues.append("禁止 lookaround（需显式例外）")
    # 逐个检查无界重复 token 的直接主体
    def walk(sub: Iterable[tuple[Any, Any]]) -> None:
        if _has_wildcard_then_overlap_repeat(sub):
            issues.append("禁止无界通配后接可重叠重复")
        for op, av in _iter_ops(sub):
            if op in _REPEAT_OPS and av[1] == _UNBOUNDED:
                body = av[2]
                if _contains_unbounded_repeat(body):
                    issues.append("禁止嵌套无界量词")
                elif _nullable(body):
                    issues.append("禁止无界量词包裹可空主体")
                elif _has_overlapping_branch(body):
                    issues.append("禁止无界量词包裹重叠交替")
            for child in _subparts(op, av):
                walk(child)

    walk(parsed)
    # 去重并保持出现顺序
    seen: set[str] = set()
    unique: list[str] = []
    for item in issues:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def validate_regex_safety(pattern: str, *, owner: str = "规则") -> None:
    """正则不安全时抛出 RegexSafetyError（消息含规则归属与问题原因）。"""
    issues = regex_safety_issues(pattern)
    if issues:
        raise RegexSafetyError(f"{owner} 正则不安全 ({'；'.join(issues)}): {pattern}")
