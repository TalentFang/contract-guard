"""eval_gate 发布门禁与 provenance/覆盖校验单元测试。"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.eval_gate import gate_reports

ROOT = Path(__file__).resolve().parents[1]
CASES_SHA = "a" * 64
RULES_SHA = "b" * 64
CODE_SHA = "c" * 40


def _rules_list(count: int = 69):
    return [
        {"rule_id": f"R{i}", "support": 1, "negative_support": 1}
        for i in range(count)
    ]


def _report(
    label: str,
    *,
    cases_sha: str = CASES_SHA,
    rules_sha: str = RULES_SHA,
    code_sha: str = CODE_SHA,
    dirty: bool = False,
    case_count: int = 128,
    rule_count: int = 69,
    rules=None,
    passed: bool = True,
    must_not_match: int = 0,
    must_not_match_zero: bool = True,
    provenance_override: dict | None = None,
):
    prov = {
        "label": label,
        "input_cases_sha256": cases_sha,
        "cases_sha256": cases_sha,
        "rules_sha256": rules_sha,
        "code_sha": code_sha,
        "dirty": dirty,
        "timestamp": "2026-12-21T00:00:00+00:00",
        "time": "2026-12-21T00:00:00+00:00",
    }
    if provenance_override:
        prov.update(provenance_override)
    return {
        "label": label,
        "case_count": case_count,
        "rule_count": rule_count,
        "rules": _rules_list(rule_count) if rules is None else rules,
        "must_not_match": must_not_match,
        "checks": {
            "passed": passed,
            "must_not_match_zero": must_not_match_zero,
            "operational_precision_ok": True,
            "low_precision_ok": True,
        },
        "provenance": prov,
    }


def _write(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _run_cli(*args: str):
    return subprocess.run(
        [sys.executable, "-m", "tools.eval_gate", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_gate_passes_with_complete_provenance_and_shas(tmp_path):
    dev = _report("dev")
    holdout = _report("holdout")
    ok, reasons, diagnostics = gate_reports(
        dev,
        holdout,
        holdout_sha256=CASES_SHA,
        rules_sha256=RULES_SHA,
        code_sha=CODE_SHA,
    )
    assert ok is True, reasons
    assert reasons == []
    assert diagnostics["holdout_cases_sha256"] == CASES_SHA
    assert diagnostics["rules_sha256"] == RULES_SHA
    assert diagnostics["code_sha"] == CODE_SHA

    dev_p = _write(tmp_path / "dev.json", dev)
    holdout_p = _write(tmp_path / "holdout.json", holdout)
    proc = _run_cli(
        "--dev-report",
        str(dev_p),
        "--holdout-report",
        str(holdout_p),
        "--holdout-sha256",
        CASES_SHA,
        "--rules-sha256",
        RULES_SHA,
        "--code-sha",
        CODE_SHA,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "eval gate PASS" in proc.stdout


def test_gate_cli_missing_and_invalid_reports_exit_2(tmp_path):
    missing = tmp_path / "missing.json"
    holdout_p = _write(tmp_path / "holdout.json", _report("holdout"))
    proc = _run_cli(
        "--dev-report", str(missing), "--holdout-report", str(holdout_p)
    )
    assert proc.returncode == 2
    assert "报告不存在" in proc.stderr

    bad = tmp_path / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    proc2 = _run_cli(
        "--dev-report", str(bad), "--holdout-report", str(holdout_p)
    )
    assert proc2.returncode == 2
    assert "不是合法 JSON" in proc2.stderr


def test_gate_cli_sha_mismatch_and_dirty(tmp_path):
    dev_p = _write(tmp_path / "dev.json", _report("dev"))
    holdout_p = _write(tmp_path / "holdout.json", _report("holdout"))
    base = [
        "--dev-report",
        str(dev_p),
        "--holdout-report",
        str(holdout_p),
    ]
    proc = _run_cli(
        *base,
        "--holdout-sha256",
        "0" * 64,
        "--rules-sha256",
        "1" * 64,
        "--code-sha",
        "0" * 40,
    )
    assert proc.returncode == 1
    assert "input_cases_sha256 与期望 SHA 不匹配" in proc.stderr
    assert "rules_sha256 与期望 SHA 不匹配" in proc.stderr
    assert "code_sha 与期望 SHA 不匹配" in proc.stderr

    dirty_dev_p = _write(tmp_path / "dev-dirty.json", _report("dev", dirty=True))
    dirty_holdout_p = _write(
        tmp_path / "holdout-dirty.json", _report("holdout", dirty=True)
    )
    dirty_args = [
        "--dev-report",
        str(dirty_dev_p),
        "--holdout-report",
        str(dirty_holdout_p),
    ]
    rejected = _run_cli(*dirty_args)
    assert rejected.returncode == 1
    assert "dirty=true" in rejected.stderr
    allowed = _run_cli(*dirty_args, "--allow-dirty")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr

    # 任一报告污染状态都会被 --allow-dirty 之外拒绝
    mixed_p = _write(
        tmp_path / "holdout-dirty-only.json", _report("holdout", dirty=True)
    )
    mixed = _run_cli(
        "--dev-report",
        str(dev_p),
        "--holdout-report",
        str(mixed_p),
    )
    assert mixed.returncode == 1


def test_gate_cli_coverage_insufficient_and_missing_provenance(tmp_path):
    dev_p = _write(tmp_path / "dev.json", _report("dev"))
    cases = [
        ("case-count", {"case_count": 127}, "case_count 不足"),
        ("rule-count", {"rule_count": 60, "rules": _rules_list(60)}, "rule_count 不足"),
        (
            "rule-negative-gap",
            {
                "rules": [
                    {"rule_id": f"R{i}", "support": 1, "negative_support": 0 if i == 0 else 1}
                    for i in range(69)
                ]
            },
            "负例覆盖不足",
        ),
        (
            "rule-positive-gap",
            {
                "rules": [
                    {"rule_id": f"R{i}", "support": 0 if i == 0 else 1, "negative_support": 1}
                    for i in range(69)
                ]
            },
            "正例覆盖不足",
        ),
        (
            "missing-dirty",
            {"provenance_override": {"dirty": None}},
            "dirty 必须为布尔值",
        ),
        (
            "unknown-code-sha",
            {"provenance_override": {"code_sha": "unknown"}},
            "code_sha 缺失或为 unknown",
        ),
        (
            "missing-timestamp",
            {"provenance_override": {"timestamp": None, "time": None}},
            "缺少 timestamp/time",
        ),
    ]
    for idx, (name, overrides, expected) in enumerate(cases):
        holdout = _report("holdout", **overrides)
        holdout_p = _write(tmp_path / f"holdout-{idx}-{name}.json", holdout)
        proc = _run_cli(
            "--dev-report", str(dev_p), "--holdout-report", str(holdout_p)
        )
        assert proc.returncode == 1, (name, proc.stdout, proc.stderr)
        assert expected in proc.stderr, (name, proc.stderr)

    # 报告 label/checks/规则 SHA 对齐及 missing checks 直接校验函数
    dev = _report("dev")
    hold = _report("holdout")
    bad = copy.deepcopy(hold)
    bad["label"] = "dev"
    ok, reasons, _ = gate_reports(dev, bad)
    assert not ok and any("label" in r for r in reasons)
    bad2 = copy.deepcopy(hold)
    bad2["checks"]["passed"] = False
    ok2, reasons2, _ = gate_reports(dev, bad2)
    assert not ok2 and any("checks.passed" in r for r in reasons2)
    bad3 = copy.deepcopy(hold)
    bad3["provenance"]["rules_sha256"] = "d" * 64
    ok3, reasons3, _ = gate_reports(dev, bad3)
    assert not ok3 and any("rules_sha256 不一致" in r for r in reasons3)


def test_eval_holdout_coverage_is_required_automatically(tmp_path):
    from tools.eval_rules import evaluate

    path = tmp_path / "holdout-small.jsonl"
    row = {
        "case_id": "Z01-positive-1",
        "scenario": "rental",
        "text": "租赁期满后，乙方押金不予退还。",
        "expected_rules": ["Z01"],
        "type": "positive",
        "severity_expect": "high",
    }
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    kwargs = dict(
        min_recall=0.0,
        min_high_risk_recall=0.0,
        min_precision=0.0,
        min_negative_per_rule=0,
        require_all_rules_covered=False,
        min_rules=0,
        label="holdout",
    )
    result = evaluate(path, **kwargs)
    assert result["case_count"] == 1
    assert result["holdout_coverage"]["min_cases_ok"] is False
    assert result["checks"]["holdout_coverage_ok"] is False
    assert result["checks"]["passed"] is False
