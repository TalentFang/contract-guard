"""M2 C 线：规则正则编译安全与病态输入性能保护测试。"""

from __future__ import annotations

import re
import time

import pytest

from app.parse import PageText
from app.rules import load_rules, match_rules
from app.split import split_clauses

# 嵌套无界量词的粗略静态检查（如 (a+)+ / (a*)* / (a+){2,}）
NESTED_UNBOUNDED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d*,?\d*\})")


def test_all_rule_patterns_compile_and_are_not_nested():
    rules = load_rules()
    assert len(rules) == 64
    for rule in rules:
        assert len(rule.compiled) == len(rule.patterns)
        assert len(rule.compiled_negations) == len(rule.negations)
        for raw in [*rule.patterns, *rule.negations]:
            assert raw.strip(), f"{rule.id} 存在空正则"
            assert not NESTED_UNBOUNDED_QUANTIFIER.search(raw), (
                f"{rule.id} 疑似嵌套无界量词: {raw}"
            )


@pytest.mark.parametrize("repeat", [200])
def test_pathological_inputs_bounded_time(repeat):
    rules = load_rules()
    # 重复关键词、长否定/长无标点串，覆盖逐规则 finditer 的最坏回溯入口
    chunks = [
        "押金不退，不承担赔偿责任，最终解释权，试用期，自动续费，社保，公积金，"
        "包过，保证就业，人身伤害概不负责，遗失不赔，分期贷款，退款，"
    ]
    stress_text = "，".join([chunks[0]] * repeat) + "。"
    no_punct = ("押金不退不承担赔偿责任" * repeat) + "。"
    neg_text = ("不" * (repeat * 2)) + "承担" + ("赔偿" * repeat) + "。"
    clauses = split_clauses(
        [PageText(page_no=1, text=t, source="text") for t in (stress_text, no_punct, neg_text)]
    )
    started = time.perf_counter()
    max_rule_elapsed = 0.0
    for rule in rules:
        t0 = time.perf_counter()
        match_rules(clauses, scenario=rule.scenario, rules=[rule])
        elapsed = time.perf_counter() - t0
        if elapsed > max_rule_elapsed:
            max_rule_elapsed = elapsed
    total = time.perf_counter() - started
    # 单条规则处理约 1 万字符输入应远低于 50ms 上限；给本地抖动留出余量
    assert max_rule_elapsed < 0.05, f"单规则最慢 {max_rule_elapsed * 1000:.1f}ms"
    assert total < 2.0, f"规则安全测试总耗时 {total:.2f}s"
