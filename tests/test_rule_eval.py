"""M2 C 线：规则库规模/分布与 dev 评测集阈值集成测试。"""

from __future__ import annotations

import json
import os
import re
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
    "租房": 17,
    "劳动": 15,
    "保险": 9,
    "培训贷": 9,
    "健身/预付": 10,
    "通用": 9,
}
V2_NEW_RULE_IDS = {"Z16", "Z17", "L14", "L15", "F10"}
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


def test_rule_library_has_69_rules_v2_metadata():
    payload = _rules_payload()
    rules = payload["rules"]
    ids = [r["id"] for r in rules]
    assert len(rules) >= 60
    assert len(rules) == 69
    assert len(ids) == len(set(ids))
    assert payload.get("version") == "v2"
    assert "69" in str(payload.get("source", "")) + str(payload.get("note", ""))
    assert V2_NEW_RULE_IDS <= set(ids)
    assert "B08" not in ids
    # 现有 32 条规则保留不删除
    assert BASELINE_32_IDS <= set(ids)
    counts = Counter(r["scenario"] for r in rules)
    assert dict(counts) == TARGET_DISTRIBUTION
    severities = Counter(r["severity"] for r in rules)
    assert set(severities) == {"high", "medium", "low"}
    assert severities == {"high": 39, "medium": 26, "low": 4}
    assert counts["通用"] >= 1
    expected_ids_by_scenario = {
        "租房": {f"Z{i:02d}" for i in range(1, 18)},
        "劳动": {f"L{i:02d}" for i in range(1, 16)},
        "保险": {f"B{i:02d}" for i in range(1, 8)} | {"B09", "B10"},
        "培训贷": {f"T{i:02d}" for i in range(1, 10)},
        "健身/预付": {f"F{i:02d}" for i in range(1, 11)},
        "通用": {f"G{i:02d}" for i in range(1, 10)},
    }
    for scenario, expected_ids in expected_ids_by_scenario.items():
        actual_ids = {r["id"] for r in rules if r["scenario"] == scenario}
        assert actual_ids == expected_ids, (scenario, sorted(expected_ids - actual_ids), sorted(actual_ids - expected_ids))
    for rid in V2_NEW_RULE_IDS:
        rule = next(r for r in rules if r["id"] == rid)
        assert rule["severity"] == "high"
    for rule in rules:
        assert rule["patterns"] and rule["negations"], rule["id"]
        assert rule["keywords"] and rule["explain"] and rule["fix"], rule["id"]
        assert all(isinstance(p, str) and p.strip() for p in rule["patterns"] + rule["negations"]), rule["id"]


def test_development_eval_meets_thresholds():
    result = evaluate(DEV_CASES)
    overall = result["overall"]
    assert result["rule_count"] == 69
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
    assert overall["precision_strict"] == overall["precision"]
    assert overall["precision_operational"] >= 0.85
    assert result["checks"]["operational_precision_ok"] is True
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
    assert types["positive"] >= 69
    assert types["negation"] + types["hard_negative"] >= 128
    scenarios = {c["scenario"] for c in cases}
    assert scenarios == {"rental", "labor", "insurance", "training_loan", "fitness", "general"}
    rule_ids = {r["id"] for r in _rules_payload()["rules"]}
    negative_covered: set[str] = set()
    for case in cases:
        assert "negative_for" not in case
        if case["type"] in NEGATIVE_TYPES:
            assert case["expected_rules"] == []
            assert case["severity_expect"] == "any"
            match = re.match(r"^([A-Za-z]+\d{2})-", case["case_id"])
            assert match and match.group(1) in rule_ids, case["case_id"]
            negative_covered.add(match.group(1))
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
        ({**base, "severity_expect": 3}, "必须是字符串"),
        ({**base, "expected_rules": "Z01"}, "必须是字符串数组"),
        ({**base, "expected_rules": ["Z01", 2]}, "必须是字符串数组"),
        ({**base, "negative_for": ["Z01"]}, "未知字段"),
        ({**base, "text": ""}, "不能为空"),
        ({**base, "text": "   \n\t"}, "不能为空"),
        ({**base, "text": "押" * 200001}, "超过上限"),
        ({**base, "type": "unknown"}, "未知 type"),
        ({**base, "scenario": "unknown"}, "未知 scenario"),
        ({**base, "notes": 123}, "notes 必须是字符串"),
    ]
    for idx, (row, pattern) in enumerate(invalid_rows):
        path = _write_cases(tmp_path / f"bad-{idx}.jsonl", [row])
        with pytest.raises(EvalDataError, match=pattern):
            evaluate(path)


def test_eval_rejects_blank_and_comment_lines(tmp_path):
    valid = {
        "case_id": "Z01-jsonl-strict-1",
        "scenario": "rental",
        "text": "租赁期满后，乙方押金不予退还。",
        "expected_rules": ["Z01"],
        "forbidden_rules": [],
        "type": "positive",
        "severity_expect": "high",
    }
    valid_line = json.dumps(valid, ensure_ascii=False)
    for name, content, pattern in [
        ("blank-middle.jsonl", valid_line + "\n\n" + valid_line + "\n", "禁止空行"),
        ("blank-whitespace.jsonl", "   \n" + valid_line + "\n", "禁止空行"),
        ("comment.jsonl", "# comment\n" + valid_line + "\n", "禁止注释行"),
    ]:
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        with pytest.raises(EvalDataError, match=pattern):
            load_cases(path)


def test_eval_default_min_rules_is_frozen_69(tmp_path):
    payload = _rules_payload()
    payload["rules"] = payload["rules"][:60]
    rules_path = tmp_path / "rules60.json"
    rules_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    cases_path = _write_cases(
        tmp_path / "default-min-rules.jsonl",
        [{
            "case_id": "Z01-default-min-rules-1",
            "scenario": "rental",
            "text": "租赁期满后，乙方押金不予退还。",
            "expected_rules": ["Z01"],
            "forbidden_rules": [],
            "type": "positive",
            "severity_expect": "high",
        }],
    )
    result = evaluate(
        cases_path,
        rules_path=rules_path,
        min_negative_per_rule=0,
        require_all_rules_covered=False,
    )
    assert result["thresholds"]["min_rules"] == 69
    assert result["checks"]["rule_count_ok"] is False
    assert result["checks"]["passed"] is False


def test_precision_and_negative_coverage_are_hard_gates():
    precision_gate = evaluate(DEV_CASES, min_precision=1.01)
    assert precision_gate["checks"]["precision_ok"] is False
    assert precision_gate["checks"]["passed"] is False

    negative_gate = evaluate(DEV_CASES, min_negative_per_rule=3)
    assert negative_gate["checks"]["negative_coverage_ok"] is False
    assert negative_gate["checks"]["passed"] is False
    assert len(negative_gate["rules"]) == 69
    gaps = set(negative_gate["negative_coverage_gaps"])
    expected_gaps = {
        st["rule_id"] for st in negative_gate["rules"] if st["negative_support"] < 3
    }
    assert gaps == expected_gaps
    assert gaps
    assert "Z16" not in gaps
    assert "B10" in gaps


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


def test_allowed_rules_affect_operational_diagnostic_not_strict_gate(tmp_path):
    base = {
        "case_id": "allowed-1",
        "scenario": "rental",
        "text": "承租人逾期交租的，押金作为违约金不予退还。",
        "expected_rules": ["Z02"],
        "allowed_rules": ["Z01", "Z02"],
        "forbidden_rules": [],
        "type": "positive",
        "severity_expect": "any",
    }
    path = _write_cases(tmp_path / "allowed.jsonl", [base])
    kwargs = dict(
        min_precision=0.9,
        min_negative_per_rule=0,
        require_all_rules_covered=False,
        min_rules=0,
    )
    strict_fail = evaluate(path, **kwargs)
    ov = strict_fail["overall"]
    assert ov["strict_fp_total"] == 1
    assert ov["operational_fp_total"] == 0
    assert ov["allowed_extra_hits_total"] == 1
    assert ov["allowed_extra_hits"] == [{"case_id": "allowed-1", "rules": ["Z01"]}]
    assert ov["precision_strict"] == 0.5
    assert ov["precision_operational"] == 1.0
    assert ov["precision"] == 0.5
    assert strict_fail["checks"]["precision_ok"] is False
    assert strict_fail["checks"]["operational_precision_ok"] is True
    assert strict_fail["checks"]["must_not_match_zero"] is True
    assert strict_fail["checks"]["passed"] is False

    relaxed = evaluate(path, min_precision=0.4, min_negative_per_rule=0,
                       require_all_rules_covered=False, min_rules=0)
    assert relaxed["checks"]["precision_ok"] is True
    assert relaxed["checks"]["passed"] is True


def test_must_not_match_gate_fails_passed_and_cli_exit_code(tmp_path):
    """forbidden_rules（must_not_match）命中时 checks 与 CLI 退出码必须失败。"""
    dev_lines = DEV_CASES.read_text(encoding="utf-8").splitlines()
    extra = {
        "case_id": "G02-must-not-match-1",
        "scenario": "general",
        "text": "自动续费默认勾选，未经用户主动选择开通。",
        "expected_rules": [],
        "forbidden_rules": ["G02"],
        "type": "hard_negative",
        "severity_expect": "any",
    }
    cases_path = tmp_path / "dev-with-must-not.jsonl"
    cases_path.write_text(
        "\n".join(dev_lines + [json.dumps(extra, ensure_ascii=False)]) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "eval-must-not.json"
    proc = subprocess.run(
        [sys.executable, "-m", "tools.eval_rules", "--cases", str(cases_path), "--json-out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["must_not_match"] == 1
    assert data["must_not_match_failures"] == [
        {"case_id": "G02-must-not-match-1", "must_not_match": ["G02"], "hits": ["G02"]}
    ]
    assert data["checks"]["must_not_match_zero"] is False
    assert data["checks"]["passed"] is False
    # 仅 must_not_match_zero 导致失败，其他阈值保持通过（含 strict precision 与 negFP）
    assert data["checks"]["precision_ok"] is True
    assert data["checks"]["negative_fp_ok"] is True
    assert data["checks"]["recall_ok"] is True


def test_allowed_rules_schema_validation(tmp_path):
    base = {
        "case_id": "allowed-bad",
        "scenario": "rental",
        "text": "押金不予退还。",
        "expected_rules": ["Z01"],
        "forbidden_rules": [],
        "type": "positive",
        "severity_expect": "any",
    }
    rows = [
        ({**base, "allowed_rules": ["Z02"]}, "必须包含 expected_rules"),
        ({**base, "allowed_rules": ["Z01", "Z01"]}, "allowed_rules 含重复"),
        ({**base, "allowed_rules": "Z01"}, "allowed_rules 必须是字符串数组"),
        ({**base, "allowed_rules": ["Z01", "Z02"], "forbidden_rules": ["Z02"]}, "不得相交"),
    ]
    for idx, (row, pattern) in enumerate(rows):
        path = _write_cases(tmp_path / f"bad-allowed-{idx}.jsonl", [row])
        with pytest.raises(EvalDataError, match=pattern):
            evaluate(path)


def test_eval_provenance_fields_and_mixed_severity_any_match(tmp_path):
    rows = [
        {
            "case_id": "mix-1",
            "scenario": "rental",
            "text": "租赁期满后，乙方押金不予退还。",
            "expected_rules": ["Z01", "Z13"],
            "type": "positive",
            "severity_expect": "medium",
        },
    ]
    path = _write_cases(tmp_path / "mixed.jsonl", rows)
    kwargs = dict(
        min_recall=0.0,
        min_high_risk_recall=0.0,
        min_precision=0.0,
        min_negative_per_rule=0,
        require_all_rules_covered=False,
        min_rules=0,
        code_sha="a" * 40,
        dirty=False,
        label="dev",
    )
    result = evaluate(path, **kwargs)
    prov = result["provenance"]
    assert prov["label"] == "dev"
    assert re.fullmatch(r"[0-9a-f]{64}", prov["input_cases_sha256"])
    assert re.fullmatch(r"[0-9a-f]{64}", prov["rules_sha256"])
    assert prov["code_sha"] == "a" * 40
    assert prov["dirty"] is False
    assert prov["timestamp"] == prov["time"]
    # 混合 severity expected：any-match 通过（medium 与 Z13 相等）
    assert result["severity_mismatch"] == []
    assert result["severity_mismatch_count"] == 0
    assert result["checks"]["severity_expect_ok"] is True
    # 期望 low 但 Z01 为 high -> mismatch 并失败
    only_bad = _write_cases(
        tmp_path / "sevbad.jsonl",
        [
            {
                "case_id": "mix-2",
                "scenario": "rental",
                "text": "租赁期满后，乙方押金不予退还。",
                "expected_rules": ["Z01"],
                "type": "positive",
                "severity_expect": "low",
            }
        ],
    )
    bad = evaluate(only_bad, **kwargs)
    assert bad["severity_mismatch"] == [
        {
            "case_id": "mix-2",
            "severity_expect": "low",
            "expected_rules": ["Z01"],
            "actual_severities": ["high"],
        }
    ]
    assert bad["checks"]["severity_expect_ok"] is False
    assert bad["checks"]["passed"] is False


def test_eval_cli_strict_schema_exit_code_and_holdout_sha(tmp_path):
    bad = _write_cases(
        tmp_path / "bad-schema.jsonl",
        [
            {
                "case_id": "bad-1",
                "scenario": "rental",
                "text": "押金不予退还。",
                "expected_rules": ["Z01"],
                "type": "positive",
                "severity_expect": "any",
                "negative_for": ["Z01"],
            }
        ],
    )
    out = tmp_path / "bad-out.json"
    proc = subprocess.run(
        [sys.executable, "-m", "tools.eval_rules", "--cases", str(bad), "--json-out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "未知字段" in proc.stderr
    assert not out.exists()

    # holdout SHA 不匹配应在生成报告前非 0
    mismatch = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.eval_rules",
            "--label",
            "holdout",
            "--holdout-sha256",
            "0" * 64,
            "--require-holdout-coverage",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert mismatch.returncode == 2, mismatch.stdout + mismatch.stderr
    assert "SHA-256" in mismatch.stderr

    # 合法 dev 报告记录 --code-sha 与 --dirty
    out2 = tmp_path / "dev-report.json"
    ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.eval_rules",
            "--json-out",
            str(out2),
            "--code-sha",
            "b" * 40,
            "--dirty",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    data = json.loads(out2.read_text(encoding="utf-8"))
    assert data["provenance"]["code_sha"] == "b" * 40
    assert data["provenance"]["dirty"] is True
    assert {"label", "input_cases_sha256", "rules_sha256", "code_sha", "dirty", "timestamp", "time"} <= set(
        data["provenance"]
    )
