"""M2 C 线：规则正则静态安全禁令、病态输入性能与硬超时门禁测试。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.parse import PageText
from app.rules import load_rules, match_rules
from app.rules.safety import RegexSafetyError, regex_safety_issues, validate_regex_safety
from app.split import split_clauses
from tools.rule_safety_bench import (
    DEFAULT_MAX_CHARS,
    build_worst_case_samples,
    run_benchmark,
)

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "tools" / "rule_safety_bench.py"


def test_all_rule_patterns_pass_static_safety_check():
    rules = load_rules()
    assert len(rules) == 64
    for rule in rules:
        assert len(rule.compiled) == len(rule.patterns)
        assert len(rule.compiled_negations) == len(rule.negations)
        for raw in [*rule.patterns, *rule.negations]:
            assert raw.strip(), f"{rule.id} 存在空正则"
            assert regex_safety_issues(raw) == [], (rule.id, raw, regex_safety_issues(raw))


@pytest.mark.parametrize(
    "pattern, expected_issue",
    [
        (r"(a)\1", "回溯引用"),
        (r"(?P<x>a)(?P=x)", "回溯引用"),
        (r"(a+)+", "嵌套无界量词"),
        (r"(a*)*", "嵌套无界量词"),
        (r"(a+){2,}", "嵌套无界量词"),
        (r"(?:a|aa)+", "重叠交替"),
        (r"(?:foo|foobar)+", "重叠交替"),
        (r"(?:ab|ab)+", "重叠交替"),
        (r"(?:a?|b)+", "可空主体"),
    ],
)
def test_unsafe_regex_patterns_are_rejected(pattern, expected_issue):
    issues = regex_safety_issues(pattern)
    assert any(expected_issue in issue for issue in issues), (pattern, issues)
    with pytest.raises(RegexSafetyError) as excinfo:
        validate_regex_safety(pattern)
    assert expected_issue in str(excinfo.value)


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?:ab|cd)+",
        r"(?:foo|bar){1,3}",
        r"[^。]{0,24}",
        r"押金(不退|不予退还)",
        r"(?:a|b)+",
    ],
)
def test_safe_regex_patterns_allowed(pattern):
    assert regex_safety_issues(pattern) == []


def test_rule_loader_rejects_unsafe_rule_file(tmp_path):
    path = tmp_path / "unsafe_rules.json"
    path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "X01",
                        "scenario": "通用",
                        "title": "unsafe",
                        "severity": "low",
                        "patterns": [r"(a+)+"],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="正则不安全"):
        load_rules(path)


def test_worst_case_sample_generator_reaches_max_contract_length():
    samples = build_worst_case_samples(DEFAULT_MAX_CHARS)
    assert DEFAULT_MAX_CHARS == 200000
    assert set(samples) == {
        "repeat_a",
        "long_whitespace",
        "repeat_punct",
        "nested_negation",
        "keyword_stress",
    }
    for name, text in samples.items():
        assert 0 < len(text) <= DEFAULT_MAX_CHARS, name
        assert len(text) == DEFAULT_MAX_CHARS, name


def test_rule_safety_bench_hard_timeout_and_slowest_output(tmp_path):
    out = tmp_path / "bench.json"
    progress = tmp_path / "progress.jsonl"
    cmd = [
        sys.executable,
        str(BENCH),
        "--json-out",
        str(out),
        "--progress-out",
        str(progress),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=25,
        )
    except subprocess.TimeoutExpired as exc:
        last = ""
        if progress.exists():
            lines = [ln for ln in progress.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                last = lines[-1]
        pytest.fail(
            "规则安全基准硬超时（25s 进程强杀），"
            f"最后执行规则: {last}; stderr={exc.stderr!r}"
        )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["max_text_chars"] == DEFAULT_MAX_CHARS
    assert data["rule_count"] == 64
    assert data["rule_runs"] == 64 * 5
    assert data["checks"]["all_64_rules_tested"] is True
    assert data["checks"]["slowest_run_under_hard_rule"] is True
    assert data["checks"]["total_under_hard_limit"] is True
    assert data["checks"]["passed"] is True
    assert data["slowest_rule"]["rule_id"]
    assert data["slowest_rule"]["rule_id"] in data["per_rule_total_seconds"]
    assert data["slowest_single_run"]["rule_id"]
    assert data["slowest_single_run"]["sample"] in {
        "repeat_a",
        "long_whitespace",
        "repeat_punct",
        "nested_negation",
        "keyword_stress",
    }
    assert f"slowest_rule={data['slowest_rule']['rule_id']}" in proc.stdout
    assert data["slowest_single_run"]["seconds"] <= 0.5


def test_bench_gate_fails_when_total_hard_limit_exceeded():
    result = run_benchmark(max_chars=2000, hard_total_seconds=0.0)
    assert result["checks"]["total_under_hard_limit"] is False
    assert result["checks"]["passed"] is False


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
    # 单条规则处理约 1 万字符输入应远低于 50ms 软告警上限；给本地抖动留出余量
    assert max_rule_elapsed < 0.05, f"单规则最慢 {max_rule_elapsed * 1000:.1f}ms"
    assert total < 2.0, f"规则安全测试总耗时 {total:.2f}s"
