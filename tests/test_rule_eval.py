"""M2 C 线：规则库规模/分布与 dev 评测集阈值集成测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tools.eval_rules import EvalDataError, evaluate, load_cases

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "app" / "rules" / "rules.json"
DEV_CASES = ROOT / "tests" / "eval" / "dev_cases.jsonl"

TARGET_DISTRIBUTION = {
    "租房": 15,
    "劳动": 13,
    "保险": 9,
    "培训贷": 9,
    "健身/预付": 9,
    "通用": 9,
}
BASELINE_32_IDS = {
    *(f"Z{i:02d}" for i in range(1, 10)),
    *(f"L{i:02d}" for i in range(1, 8)),
    *(f"B{i:02d}" for i in range(1, 5)),
    *(f"T{i:02d}" for i in range(1, 5)),
    *(f"F{i:02d}" for i in range(1, 5)),
    *(f"G{i:02d}" for i in range(1, 5)),
}
NEGATIVE_TYPES = {"negation", "negative", "hard_negative"}


def _rules_payload() -> dict:
    return json.loads(RULES_FILE.read_text(encoding="utf-8"))


def _write_cases(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_rule_library_has_64_rules():
    payload = _rules_payload()
    rules = payload["rules"]
    ids = [r["id"] for r in rules]
    assert len(rules) >= 60
    assert len(rules) == 64
    assert len(ids) == len(set(ids))
    assert "64" in str(payload.get("source", "")) + str(payload.get("note", ""))
    # 现有 32 条规则保留不删除
    assert BASELINE_32_IDS <= set(ids)
    counts = Counter(r["scenario"] for r in rules)
    assert dict(counts) == TARGET_DISTRIBUTION
    severities = Counter(r["severity"] for r in rules)
    assert set(severities) == {"high", "medium", "low"}
    assert severities["high"] >= 34
    assert counts["通用"] >= 1


def test_development_eval_meets_thresholds():
    result = evaluate(DEV_CASES)
    overall = result["overall"]
    assert result["rule_count"] == 64
    assert result["case_count"] >= 160
    assert result["checks"]["all_rules_covered"] is True
    assert result["checks"]["precision_ok"] is True
    assert result["checks"]["negative_coverage_ok"] is True
    assert result["checks"]["passed"] is True
    assert result["uncovered_rules"] == []
    assert result["negative_coverage_gaps"] == []
    assert result["checks"]["recall_ok"] is True
    assert result["checks"]["high_risk_recall_ok"] is True
    assert result["checks"]["negative_fp_ok"] is True
    assert overall["recall"] >= 0.90, result["failures"]
    assert overall["high_risk_recall"] >= 0.95, result["failures"]
    assert overall["negative_fp_rate"] <= 0.10, result["failures"]
    assert overall["precision"] >= 0.85, result["failures"]
    assert overall["negative_unattributed_cases"] == []
    # 每条规则至少 1 条正例、至少 1 条 dev 负例
    for st in result["rules"]:
        assert st["support"] >= 1, f"规则 {st['rule_id']} 缺少评测正例"
        assert st["negative_support"] >= 1, f"规则 {st['rule_id']} 缺少 dev 负例"
    # 评测可追溯：文件 SHA-256 + 代码 SHA + label
    prov = result["provenance"]
    assert prov["label"] == "dev"
    assert len(prov["cases_sha256"]) == 64
    assert len(prov["rules_sha256"]) == 64
    assert prov["code_sha"]


def test_dev_cases_schema_and_type_distribution():
    cases = load_cases(DEV_CASES)
    types = Counter(c["type"] for c in cases)
    assert set(types) == {"positive", "paraphrase", "negation", "hard_negative"}
    assert types["positive"] >= 64
    assert types["negation"] + types["hard_negative"] >= 128
    scenarios = {c["scenario"] for c in cases}
    assert len(scenarios) == 6
    rule_ids = {r["id"] for r in _rules_payload()["rules"]}
    negative_covered: set[str] = set()
    for case in cases:
        if case["type"] in NEGATIVE_TYPES:
            assert case["expected_rules"] == []
            assert case["severity_expect"] == "any"
            assert case["negative_for"], f"负例 {case['case_id']} 缺 negative_for"
            assert set(case["negative_for"]) <= rule_ids
            negative_covered.update(case["negative_for"])
        else:
            assert case["expected_rules"], f"正例 {case['case_id']} 缺 expected_rules"
    assert rule_ids <= negative_covered, f"以下规则缺 dev 负例: {sorted(rule_ids - negative_covered)}"


def test_eval_rejects_unknown_rule(tmp_path):
    bad = _write_cases(
        tmp_path / "bad.jsonl",
        [
            {
                "case_id": "bad-1",
                "scenario": "general",
                "text": "x",
                "expected_rules": ["Z99"],
                "type": "positive",
                "severity_expect": "high",
            }
        ],
    )
    with pytest.raises(EvalDataError, match="未知规则"):
        evaluate(bad)


def test_eval_schema_strict_validation(tmp_path):
    base = {
        "case_id": "schema-1",
        "scenario": "rental",
        "text": "租赁期满后，乙方押金不予退还。",
        "expected_rules": ["Z01"],
        "forbidden_rules": [],
        "type": "positive",
        "severity_expect": "high",
    }
    invalid_rows = [
        ({**base, "expected_rules": ["Z01", "Z01"]}, "重复规则 id"),
        ({**base, "forbidden_rules": ["Z01"]}, "不得相交"),
        ({**base, "forbidden_rules": ["Z01", "Z01"]}, "重复规则 id"),
        ({**base, "severity_expect": "critical"}, "severity_expect 非法"),
        ({**base, "severity_expect": "low"}, "与规则等级不符"),
        ({**base, "negative_for": ["Z01"]}, "仅负例"),
        (
            {**base, "expected_rules": [], "type": "negation", "severity_expect": "high"},
            "必须为 any",
        ),
        (
            {
                **base,
                "expected_rules": [],
                "type": "negation",
                "severity_expect": "any",
                "negative_for": ["Z99"],
            },
            "未知规则",
        ),
    ]
    for idx, (row, pattern) in enumerate(invalid_rows):
        path = _write_cases(tmp_path / f"bad-{idx}.jsonl", [row])
        with pytest.raises(EvalDataError, match=pattern):
            evaluate(path)


def test_precision_and_negative_coverage_are_hard_gates():
    precision_gate = evaluate(DEV_CASES, min_precision=1.01)
    assert precision_gate["checks"]["precision_ok"] is False
    assert precision_gate["checks"]["passed"] is False

    negative_gate = evaluate(DEV_CASES, min_negative_per_rule=3)
    assert negative_gate["checks"]["negative_coverage_ok"] is False
    assert negative_gate["checks"]["passed"] is False
    assert len(negative_gate["negative_coverage_gaps"]) == 64


def test_eval_cli_runs_and_writes_json(tmp_path):
    out = tmp_path / "eval.json"
    proc = subprocess.run(
        [sys.executable, "-m", "tools.eval_rules", "--json-out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["checks"]["passed"] is True
    assert data["overall"]["recall"] >= 0.90
    assert data["overall"]["precision"] >= 0.85
    assert data["provenance"]["cases_sha256"]


def test_holdout_gate_requires_private_holdout_and_passes():
    """QA holdout 由环境变量 RULE_HOLDOUT_FILE 指向私有文件；缺失判未通过，不 skip。"""
    holdout = os.environ.get("RULE_HOLDOUT_FILE", "").strip()
    if not holdout:
        pytest.fail(
            "QA holdout 未提供（RULE_HOLDOUT_FILE 未设置）：按验收门禁判未通过，不 skip"
        )
    holdout_path = Path(holdout)
    if not holdout_path.is_file():
        pytest.fail(f"QA holdout 文件不存在，判未通过: {holdout_path}")
    result = evaluate(holdout_path, label="holdout")
    assert result["checks"]["passed"] is True, {
        "overall": result["overall"],
        "uncovered_rules": result["uncovered_rules"],
        "negative_coverage_gaps": result["negative_coverage_gaps"],
        "failures": result["failures"][:20],
        "provenance": result["provenance"],
    }
