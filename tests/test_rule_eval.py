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


def _rules_payload() -> dict:
    return json.loads(RULES_FILE.read_text(encoding="utf-8"))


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
    assert result["rule_count"] >= 60
    assert result["case_count"] >= 160
    assert result["checks"]["all_rules_covered"] is True
    assert result["uncovered_rules"] == []
    assert result["checks"]["recall_ok"] is True
    assert result["checks"]["high_risk_recall_ok"] is True
    assert result["checks"]["negative_fp_ok"] is True
    assert overall["recall"] >= 0.90, result["failures"]
    assert overall["high_risk_recall"] >= 0.95, result["failures"]
    assert overall["negative_fp_rate"] <= 0.10, result["failures"]
    # 每条规则至少 1 条正例
    for st in result["rules"]:
        assert st["support"] >= 1, f"规则 {st['rule_id']} 缺少评测正例"


def test_dev_cases_schema_and_type_distribution():
    cases = load_cases(DEV_CASES)
    types = Counter(c["type"] for c in cases)
    assert set(types) == {"positive", "paraphrase", "negation", "hard_negative"}
    assert types["positive"] >= 64
    assert types["negation"] + types["hard_negative"] >= 64
    scenarios = {c["scenario"] for c in cases}
    assert len(scenarios) == 6


def test_eval_rejects_unknown_rule(tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {
                "case_id": "bad-1",
                "scenario": "general",
                "text": "x",
                "expected_rules": ["Z99"],
                "type": "positive",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(EvalDataError):
        evaluate(bad)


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


def test_holdout_if_provided():
    holdout = os.environ.get("RULE_HOLDOUT_FILE", "").strip()
    if not holdout:
        pytest.skip("QA holdout run separately via RULE_HOLDOUT_FILE")
    result = evaluate(holdout, label="holdout")
    assert result["checks"]["passed"] is True, {
        "overall": result["overall"],
        "uncovered_rules": result["uncovered_rules"],
        "failures": result["failures"][:20],
    }
