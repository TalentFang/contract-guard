"""M2 C 线：规则正则静态安全门禁、v1.1 病态输入性能与硬超时门禁测试。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.config import MAX_BLOCK_CHARS, MAX_TEXT_CHARS
from app.parse import PageText
from app.rules import load_rules, match_rules
from app.rules.safety import RegexSafetyError, regex_safety_issues, validate_regex_safety
from app.split import split_clauses
from tools.rules_perf import (
    DEFAULT_MAX_BLOCK_CHARS,
    DEFAULT_MAX_CHARS,
    HARD_RULE_SECONDS,
    HARD_TOTAL_SECONDS,
    SOFT_RULE_SECONDS,
    build_worst_case_samples,
    run_benchmark,
)

ROOT = Path(__file__).resolve().parents[1]
PERF = ROOT / "tools" / "rules_perf.py"
LINT = ROOT / "tools" / "rules_lint.py"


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
        (r".*a+", "无界通配后接可重叠重复"),
        (r".+?(?:ab)+", "无界通配后接可重叠重复"),
        (r".*(?:a+)", "无界通配后接可重叠重复"),
        (r"foo(?=bar)", "lookaround"),
        (r"(?<!x)bar", "lookaround"),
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
        r".*abc",
        r".*a?",
        # 已审计的 lookaround 显式例外（规则 B03）
        r"(?<!不)保证续保",
    ],
)
def test_safe_regex_patterns_allowed(pattern):
    assert regex_safety_issues(pattern) == []


def test_rules_lint_cli_checks_all_64_patterns_and_negations(tmp_path):
    out = tmp_path / "lint.json"
    proc = subprocess.run(
        [sys.executable, str(LINT), "--json-out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    rules = load_rules()
    expected_patterns = sum(len(r.patterns) for r in rules)
    expected_negations = sum(len(r.negations) for r in rules)
    assert data["rule_count"] == 64
    assert data["pattern_count"] == expected_patterns
    assert data["negation_count"] == expected_negations
    assert data["total_checks"] == expected_patterns + expected_negations
    assert data["checks"]["rule_count_is_64"] is True
    assert data["checks"]["all_patterns_and_negations_checked"] is True
    assert data["checks"]["no_unsafe_regex"] is True
    assert data["checks"]["passed"] is True
    assert data["failures"] == []
    exceptions = data["lookaround_exceptions"]
    assert len(exceptions) == 1
    assert exceptions[0]["rule_id"] == "B03"
    assert exceptions[0]["pattern"] == "(?<!不)保证续保"
    assert "[rules-lint] rules=64" in proc.stdout


def test_rules_lint_cli_fails_with_rule_id_pattern_and_issue(tmp_path):
    rules_path = tmp_path / "unsafe_rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "X99",
                        "scenario": "通用",
                        "patterns": [r"(a)\1", r"(a+)+", r".*a+", r"(?=x)y"],
                        "negations": [],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out = tmp_path / "lint.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(LINT),
            "--rules",
            str(rules_path),
            "--json-out",
            str(out),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 1
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["checks"]["passed"] is False
    assert data["checks"]["no_unsafe_regex"] is False
    assert len(data["failures"]) == 4
    all_issues = " ".join(
        issue for failure in data["failures"] for issue in failure["issues"]
    )
    assert "回溯引用" in all_issues
    assert "嵌套无界量词" in all_issues
    assert "无界通配后接可重叠重复" in all_issues
    assert "lookaround" in all_issues
    assert all(failure["rule_id"] == "X99" for failure in data["failures"])
    assert {failure["pattern"] for failure in data["failures"]} == {
        r"(a)\1",
        r"(a+)+",
        r".*a+",
        r"(?=x)y",
    }
    assert "rule=X99" in proc.stderr
    assert "回溯引用" in proc.stderr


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


def test_worst_case_sample_generator_reaches_system_max_length():
    samples = build_worst_case_samples(DEFAULT_MAX_CHARS)
    assert DEFAULT_MAX_CHARS == MAX_TEXT_CHARS == 200000
    assert DEFAULT_MAX_BLOCK_CHARS == MAX_BLOCK_CHARS == 50000
    assert SOFT_RULE_SECONDS == 0.05
    assert HARD_RULE_SECONDS == 2.0
    assert HARD_TOTAL_SECONDS == 10.0
    assert set(samples) == {
        "repeat_a",
        "long_whitespace",
        "repeat_punct",
        "nested_negation",
        "keyword_stress",
    }
    for name, text in samples.items():
        assert len(text) == DEFAULT_MAX_CHARS, name
    with pytest.raises(ValueError):
        build_worst_case_samples(MAX_TEXT_CHARS + 1)


def test_rules_perf_full_bench_and_slowest_output(tmp_path):
    out = tmp_path / "perf.json"
    progress = tmp_path / "progress.jsonl"
    cmd = [
        sys.executable,
        str(PERF),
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
            timeout=45,
        )
    except subprocess.TimeoutExpired as exc:
        last = ""
        if progress.exists():
            lines = [
                ln
                for ln in progress.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            if lines:
                last = lines[-1]
        pytest.fail(
            "规则性能门禁硬超时（45s 进程强杀），"
            f"最后执行规则: {last}; stderr={exc.stderr!r}"
        )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["max_text_chars"] == 200000
    assert data["max_block_chars"] == 50000
    assert data["rule_count"] == 64
    assert data["rule_runs"] == 64 * 5
    assert data["expected_rule_runs"] == 64 * 5
    assert data["hard_rule_threshold_seconds"] == 2.0
    assert data["hard_rule_threshold_ms"] == 2000.0
    assert data["hard_total_threshold_seconds"] == 10.0
    assert data["soft_rule_threshold_ms"] == 50.0
    checks = data["checks"]
    assert checks["system_text_limit_fixed"] is True
    assert checks["hard_rule_limit_policy"] is True
    assert checks["hard_total_limit_policy"] is True
    assert checks["all_64_rules_tested"] is True
    assert checks["slowest_run_under_hard_rule"] is True
    assert checks["total_under_hard_limit"] is True
    assert checks["passed"] is True
    assert len(data["samples"]) == 5
    for sample in data["samples"]:
        assert sample["chars"] == 200000
        assert sample["rules_tested"] == 64
        assert sample["timed_out"] is False
        assert sample["full_pass_seconds"] <= 10.0
        assert len(sample["per_rule_seconds"]) == 64
        assert sample["checks"]["passed"] is True
    assert data["slowest_rule"]["rule_id"] in data["per_rule_total_seconds"]
    assert data["slowest_rule"]["rule_id"]
    assert data["slowest_single_run"]["rule_id"]
    assert data["slowest_single_run"]["sample"] in {
        "repeat_a",
        "long_whitespace",
        "repeat_punct",
        "nested_negation",
        "keyword_stress",
    }
    assert data["slowest_single_run"]["seconds"] <= 2.0
    assert 1 <= len(data["slowest_rules"]) <= 5
    assert data["slowest_rules"][0]["rule_id"] == data["slowest_rule"]["rule_id"]
    assert 1 <= len(data["slowest_runs"]) <= 5
    assert data["slowest_runs"][0]["rule_id"] == data["slowest_single_run"]["rule_id"]
    assert data["hard_violations"] == []
    assert data["sample_timeouts"] == []
    assert "[rules-perf]" in proc.stdout
    assert "slowest_rules=" in proc.stdout
    assert f"slowest_rule={data['slowest_rule']['rule_id']}" in proc.stdout


def test_rules_perf_single_rule_hard_timeout_kills_child(tmp_path):
    out = tmp_path / "worker.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(PERF),
            "--worker-sample",
            "repeat_a",
            "--hard-rule-ms",
            "1",
            "--json-out",
            str(out),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 1
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["sample"] == "repeat_a"
    assert data["rules_tested"] == 64
    assert data["checks"]["all_64_rules_tested"] is True
    assert data["checks"]["no_rule_hard_violations"] is False
    assert data["checks"]["passed"] is False
    assert len(data["hard_violations"]) >= 1
    violation = data["hard_violations"][0]
    assert violation["status"] == "timeout"
    assert violation["seconds"] == 0.001
    assert "硬超时" in (violation["error"] or "")


def test_rules_perf_total_hard_timeout_kills_process_group(tmp_path):
    out = tmp_path / "timeout.json"
    progress = tmp_path / "timeout.progress"
    started = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            str(PERF),
            "--samples",
            "repeat_a",
            "--hard-rule-ms",
            "500",
            "--hard-total-seconds",
            "1.0",
            "--json-out",
            str(out),
            "--progress-out",
            str(progress),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed = time.perf_counter() - started
    assert proc.returncode == 1
    assert elapsed < 5.0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["checks"]["passed"] is False
    assert data["checks"]["total_under_hard_limit"] is False
    assert data["sample_timeouts"] == ["repeat_a"]
    assert data["samples"][0]["timed_out"] is True
    assert data["samples"][0]["full_pass_seconds"] == 1.0
    assert any(v["status"] == "total_timeout" for v in data["hard_violations"])
    assert "[rules-perf]" in proc.stdout
    assert "total_timeout" in proc.stderr or "sample_timeouts" in proc.stderr
    # 进程组 kill 前已写入的逐规则进度仍可读
    progress_lines = [
        line for line in progress.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert progress_lines, "worker 在 1s 内应至少完成并记录若干规则"
    assert json.loads(progress_lines[-1])["sample"] == "repeat_a"


def test_bench_gate_fails_when_total_hard_limit_exceeded():
    result = run_benchmark(samples=["repeat_a"], hard_total_seconds=0.0)
    assert result["checks"]["total_under_hard_limit"] is False
    assert result["checks"]["passed"] is False
    assert result["sample_timeouts"] == ["repeat_a"]


def test_bench_gate_rejects_relaxed_hard_limits():
    result = run_benchmark(
        samples=["repeat_a"],
        hard_rule_seconds=2.5,
        hard_total_seconds=15.0,
    )
    assert result["checks"]["hard_rule_limit_policy"] is False
    assert result["checks"]["hard_total_limit_policy"] is False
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
