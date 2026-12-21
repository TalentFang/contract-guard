#!/usr/bin/env python3
r"""规则评测脚本：按 M2 方案 §3.4 对 dev / QA holdout 评测集计算指标。

用法:
    /home/fangkun/work-m1/venv/bin/python tools/eval_rules.py
    python -m tools.eval_rules --cases tests/eval/dev_cases.jsonl --json-out /tmp/eval.json
    python tools/eval_rules.py --cases <qa_holdout.jsonl> --label holdout

指标口径（方案 §3.4）:
  - 每条 case 以 P = 命中规则 id 集合、E = expected_rules；
    TP = |E ∩ P|，FP = |P \\ E|，FN = |E \\ P|；forbidden_hits = P ∩ forbidden_rules。
  - 整体正例召回 = ΣTP / Σ|E|（micro，expected_rules 非空的所有 case）。
  - 改写（paraphrase）召回单独统计。
  - 高风险召回 = 期望规则 severity=="high" 的 ΣTP / ΣE。
  - 否定/负例误报率 = type ∈ {negation, negative, hard_negative} 且
    (|P \\ E| > 0 或 forbidden_hits > 0) 的 case 数 / 该类 case 总数。
  - 每条规则 recall = 该规则在 E 出现的 case 中被 P 命中的比例；
    precision = 该规则 TP case 数 / 被 P 预测的 case 数；support 同 E 出现次数。
  - strict precision = ΣTP / (ΣTP + Σ|P \ E|)（micro），是硬门禁（默认 ≥0.85）：
    正例额外命中与负例命中全部计 strict FP。
  - operational precision = ΣTP / (ΣTP + Σ|P \ (E ∪ A)|)，其中 A 为 allowed_rules
    （仅用于语义并行歧义标注），仅并列报告作诊断，不替代 strict 门禁。
  - allowed_extra_hits 记录 P ∩ (A \ E) 的额外命中，仅作诊断。
  - must_not_match = Σ|P ∩ forbidden_rules|（forbidden_hits 总数），必须为 0；
    must_not_match_failures 列出命中 case 与规则，checks.must_not_match_zero 参与硬门禁。
  - 无正例覆盖的规则在 --require-all-rules-covered（默认开）下判失败。
  - 每条规则至少 1 条 dev 负例（--min-negative-per-rule 默认 1）：负例 case
    通过 ``negative_for`` 显式声明其针对的规则 id；未提供时兼容从 case_id 规则前缀推断。
    负例覆盖不足判失败。

字段语义（严格 schema）：
  - ``expected_rules`` 是**完整集合**：case 中所有应命中的规则 id，缺一即 FN，
    预测到集合外任意规则即 FP；``forbidden_rules`` 是其中必须不命中的子集，
    命中时额外计入 forbidden_hits（同时仍是 FP）。两者不能重复或相交，引用规则必须存在。
  - ``allowed_rules``：可选字符串数组；缺省不改变旧行为（A=E）。显式给出时
    必须满足 expected_rules ⊆ allowed_rules 且与 forbidden_rules 不相交；
    仅影响 operational 诊断，strict precision 仍将所有额外命中计 FP。
  - ``severity_expect``：``any`` 表示不做等级断言；否则必须为 high/medium/low，
    且所有 expected_rules 的 severity 都等于该值；无 expected_rules 的负例必须为 any。
  - ``negative_for``：可选字符串数组（仅负例 type 使用，可为空）；表示该负例用于
    覆盖哪些规则的易误报/否定场景；引用规则必须存在且不重复。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.parse import PageText  # noqa: E402
from app.rules import RULES_PATH, load_rules, match_rules  # noqa: E402
from app.split import split_clauses  # noqa: E402

DEFAULT_CASES = ROOT / "tests" / "eval" / "dev_cases.jsonl"
NEGATIVE_TYPES = {"negation", "negative", "hard_negative"}
VALID_TYPES = {"positive", "paraphrase", "negation", "negative", "hard_negative"}
# 评测集可使用英文场景键或引擎中文场景名；两者都映射到引擎 active 规则过滤值。
SCENARIO_ALIASES = {
    "rental": "租房",
    "labor": "劳动",
    "insurance": "保险",
    "training_loan": "培训贷",
    "fitness": "健身/预付",
    "general": "通用",
    "租房": "租房",
    "劳动": "劳动",
    "保险": "保险",
    "培训贷": "培训贷",
    "健身/预付": "健身/预付",
    "通用": "通用",
}
REQUIRED_CASE_KEYS = {"case_id", "scenario", "text", "expected_rules", "type"}
ALLOWED_SEVERITY_EXPECT = {"any", "high", "medium", "low"}


class EvalDataError(ValueError):
    """评测集或规则文件格式错误。"""


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取 JSONL 评测集并校验基本 schema / 场景 / 类型。"""
    path = Path(path or DEFAULT_CASES)
    if not path.is_file():
        raise EvalDataError(f"评测集不存在: {path}")
    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvalDataError(f"{path}:{line_no} JSON 解析失败: {exc}") from exc
        if not isinstance(item, dict):
            raise EvalDataError(f"{path}:{line_no} 必须是 JSON 对象")
        missing = REQUIRED_CASE_KEYS - set(item)
        if missing:
            raise EvalDataError(f"{path}:{line_no} 缺少字段: {sorted(missing)}")
        case_id = str(item["case_id"])
        if not case_id or case_id in seen_ids:
            raise EvalDataError(f"{path}:{line_no} case_id 为空或重复: {case_id!r}")
        seen_ids.add(case_id)
        scenario = str(item["scenario"])
        if scenario not in SCENARIO_ALIASES:
            raise EvalDataError(f"{path}:{line_no} 未知 scenario: {scenario!r}")
        case_type = str(item["type"])
        if case_type not in VALID_TYPES:
            raise EvalDataError(f"{path}:{line_no} 未知 type: {case_type!r}")
        expected = item["expected_rules"]
        forbidden = item.get("forbidden_rules", [])
        if not isinstance(expected, list) or not all(isinstance(x, str) for x in expected):
            raise EvalDataError(f"{path}:{line_no} expected_rules 必须是字符串数组")
        if not isinstance(forbidden, list) or not all(isinstance(x, str) for x in forbidden):
            raise EvalDataError(f"{path}:{line_no} forbidden_rules 必须是字符串数组")
        if len(expected) != len(set(expected)):
            raise EvalDataError(f"{path}:{line_no} expected_rules 含重复规则 id")
        if len(forbidden) != len(set(forbidden)):
            raise EvalDataError(f"{path}:{line_no} forbidden_rules 含重复规则 id")
        if set(expected) & set(forbidden):
            raise EvalDataError(
                f"{path}:{line_no} expected_rules 与 forbidden_rules 不得相交: "
                f"{sorted(set(expected) & set(forbidden))}"
            )
        negative_for = item.get("negative_for", [])
        if not isinstance(negative_for, list) or not all(isinstance(x, str) for x in negative_for):
            raise EvalDataError(f"{path}:{line_no} negative_for 必须是字符串数组")
        if len(negative_for) != len(set(negative_for)):
            raise EvalDataError(f"{path}:{line_no} negative_for 含重复规则 id")
        if negative_for and case_type not in NEGATIVE_TYPES:
            raise EvalDataError(f"{path}:{line_no} 仅负例(type) 可使用 negative_for")
        allowed_rules_raw = item.get("allowed_rules", [])
        if allowed_rules_raw is None:
            allowed_rules_raw = []
        if not isinstance(allowed_rules_raw, list) or not all(isinstance(x, str) for x in allowed_rules_raw):
            raise EvalDataError(f"{path}:{line_no} allowed_rules 必须是字符串数组")
        if len(allowed_rules_raw) != len(set(allowed_rules_raw)):
            raise EvalDataError(f"{path}:{line_no} allowed_rules 含重复规则 id")
        if "allowed_rules" in item:
            if not set(expected) <= set(allowed_rules_raw):
                raise EvalDataError(
                    f"{path}:{line_no} allowed_rules 必须包含 expected_rules: "
                    f"{sorted(set(expected) - set(allowed_rules_raw))}"
                )
            overlap = set(allowed_rules_raw) & set(forbidden)
            if overlap:
                raise EvalDataError(
                    f"{path}:{line_no} allowed_rules 与 forbidden_rules 不得相交: {sorted(overlap)}"
                )
        severity_expect = str(item.get("severity_expect", "any"))
        if severity_expect not in ALLOWED_SEVERITY_EXPECT:
            raise EvalDataError(
                f"{path}:{line_no} severity_expect 非法: {severity_expect!r}"
            )
        if not expected and severity_expect != "any":
            raise EvalDataError(
                f"{path}:{line_no} 无 expected_rules 的 case severity_expect 必须为 any"
            )
        if not isinstance(item["text"], str):
            raise EvalDataError(f"{path}:{line_no} text 必须是字符串")
        cases.append(
            {
                "case_id": case_id,
                "scenario": scenario,
                "text": item["text"],
                "expected_rules": list(expected),
                "forbidden_rules": list(forbidden),
                "allowed_rules": list(allowed_rules_raw),
                "type": case_type,
                "severity_expect": severity_expect,
                "negative_for": list(negative_for),
                "notes": str(item.get("notes", "")),
            }
        )
    if not cases:
        raise EvalDataError(f"评测集为空: {path}")
    return cases


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _current_code_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # pragma: no cover - 非 git 环境
        pass
    return "unknown"


def _infer_negative_for(case: dict[str, Any], known_rule_ids: set[str]) -> list[str]:
    """负例归属规则：优先显式 negative_for，否则兼容从 case_id 规则前缀推断。"""
    explicit = list(case.get("negative_for", []))
    if explicit:
        return explicit
    match = re.match(r"^([A-Za-z]+\d{2})-", case["case_id"])
    if match and match.group(1) in known_rule_ids:
        return [match.group(1)]
    return []


def _matched_rule_ids(text: str, scenario: str, rules: Iterable[Any]) -> set[str]:
    engine_scenario = SCENARIO_ALIASES.get(scenario, scenario)
    clauses = split_clauses([PageText(page_no=1, text=text, source="text")])
    hits = match_rules(clauses, scenario=engine_scenario, rules=list(rules))
    return {h.rule.id for h in hits}


def evaluate(
    cases_path: str | Path | None = None,
    *,
    rules_path: str | Path | None = None,
    min_recall: float = 0.90,
    min_high_risk_recall: float = 0.95,
    max_negative_fp: float = 0.10,
    min_precision: float = 0.85,
    min_negative_per_rule: int = 1,
    require_all_rules_covered: bool = True,
    min_rules: int = 60,
    label: str = "dev",
) -> dict[str, Any]:
    """运行评测并返回完整指标 + 阈值判定结果（不直接退出）。"""
    rules = load_rules(rules_path or RULES_PATH)
    rules_by_id = {r.id: r for r in rules}
    cases = load_cases(cases_path)

    for case in cases:
        referenced = (
            set(case["expected_rules"])
            | set(case["forbidden_rules"])
            | set(case["allowed_rules"])
            | set(case["negative_for"])
        )
        unknown = referenced - set(rules_by_id)
        if unknown:
            raise EvalDataError(f"case {case['case_id']} 引用未知规则: {sorted(unknown)}")
        sev = case["severity_expect"]
        if case["expected_rules"] and sev != "any":
            mismatch = sorted(
                rid for rid in case["expected_rules"] if rules_by_id[rid].severity != sev
            )
            if mismatch:
                raise EvalDataError(
                    f"case {case['case_id']} severity_expect={sev} 与规则等级不符: {mismatch}"
                )
        if not case["expected_rules"] and sev != "any":
            raise EvalDataError(
                f"case {case['case_id']} 无 expected_rules 但 severity_expect={sev}"
            )

    per_rule: dict[str, dict[str, Any]] = {
        r.id: {
            "rule_id": r.id,
            "scenario": r.scenario,
            "severity": r.severity,
            "support": 0,
            "predicted": 0,
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "false_negatives": [],
            "false_positives": [],
            "negative_support": 0,
        }
        for r in rules
    }

    total_tp = total_expected = 0
    total_strict_fp = total_operational_fp = 0
    allowed_extra_hits: list[dict[str, Any]] = []
    para_tp = para_expected = 0
    high_tp = high_expected = 0
    neg_total = neg_fp = 0
    forbidden_hits_total = 0
    failures: list[dict[str, Any]] = []
    must_not_match_failures: list[dict[str, Any]] = []
    positive_cases = 0
    paraphrase_cases = 0
    negative_unattributed: list[str] = []

    for case in cases:
        case_id = case["case_id"]
        predicted = _matched_rule_ids(case["text"], case["scenario"], rules)
        expected = set(case["expected_rules"])
        forbidden = set(case["forbidden_rules"])
        tp = expected & predicted
        fp = predicted - expected
        allowed_set = set(case.get("allowed_rules", [])) | expected
        operational_fp = predicted - allowed_set
        allowed_extra = predicted & (allowed_set - expected)
        if allowed_extra:
            allowed_extra_hits.append({"case_id": case_id, "rules": sorted(allowed_extra)})
        total_strict_fp += len(fp)
        total_operational_fp += len(operational_fp)
        fn = expected - predicted
        forbidden_hits = predicted & forbidden
        forbidden_hits_total += len(forbidden_hits)
        if forbidden_hits:
            must_not_match_failures.append(
                {
                    "case_id": case_id,
                    "must_not_match": sorted(forbidden),
                    "hits": sorted(forbidden_hits),
                }
            )

        if expected:
            positive_cases += 1
            total_tp += len(tp)
            total_expected += len(expected)
            if case["type"] == "paraphrase":
                paraphrase_cases += 1
                para_tp += len(tp)
                para_expected += len(expected)
            for rid in expected:
                if rules_by_id[rid].severity == "high":
                    high_expected += 1
                    if rid in tp:
                        high_tp += 1

        if case["type"] in NEGATIVE_TYPES:
            neg_total += 1
            if fp or forbidden_hits:
                neg_fp += 1
            targets = _infer_negative_for(case, set(rules_by_id))
            if not targets:
                negative_unattributed.append(case_id)
            for rid in targets:
                per_rule[rid]["negative_support"] += 1

        for rid in tp:
            per_rule[rid]["tp"] += 1
        for rid in expected:
            per_rule[rid]["support"] += 1
            if rid in fn:
                per_rule[rid]["fn"] += 1
                per_rule[rid]["false_negatives"].append(case_id)
        for rid in predicted:
            per_rule[rid]["predicted"] += 1
            if rid in fp:
                per_rule[rid]["fp"] += 1
                per_rule[rid]["false_positives"].append(case_id)

        if fp or fn or forbidden_hits:
            failures.append(
                {
                    "case_id": case_id,
                    "type": case["type"],
                    "scenario": case["scenario"],
                    "missing": sorted(fn),
                    "unexpected": sorted(fp),
                    "forbidden_hits": sorted(forbidden_hits),
                }
            )

    for st in per_rule.values():
        st["recall"] = round(st["tp"] / st["support"], 4) if st["support"] else None
        st["precision"] = round(st["tp"] / st["predicted"], 4) if st["predicted"] else None

    overall_recall = total_tp / total_expected if total_expected else 0.0
    paraphrase_recall = para_tp / para_expected if para_expected else 0.0
    high_recall = high_tp / high_expected if high_expected else 0.0
    negative_fp_rate = neg_fp / neg_total if neg_total else 0.0
    uncovered_rules = sorted(rid for rid, st in per_rule.items() if st["support"] == 0)
    under_negative_rules = sorted(
        rid
        for rid, st in per_rule.items()
        if st["negative_support"] < min_negative_per_rule
    )
    precision_strict = (
        total_tp / (total_tp + total_strict_fp)
        if (total_tp + total_strict_fp)
        else 0.0
    )
    precision_operational = (
        total_tp / (total_tp + total_operational_fp)
        if (total_tp + total_operational_fp)
        else 0.0
    )
    precision = precision_strict
    checks = {
        "rule_count_ok": len(rules) >= min_rules,
        "all_rules_covered": (not require_all_rules_covered) or not uncovered_rules,
        "recall_ok": overall_recall >= min_recall,
        "high_risk_recall_ok": high_recall >= min_high_risk_recall,
        "negative_fp_ok": negative_fp_rate <= max_negative_fp,
        "precision_ok": precision_strict >= min_precision,
        "negative_coverage_ok": not under_negative_rules,
        "must_not_match_zero": forbidden_hits_total == 0,
    }
    checks["operational_precision_ok"] = precision_operational >= min_precision
    checks["passed"] = all(
        value for key, value in checks.items() if key != "operational_precision_ok"
    )

    return {
        "label": label,
        "cases_path": str(Path(cases_path or DEFAULT_CASES)),
        "rules_path": str(Path(rules_path or RULES_PATH)),
        "provenance": {
            "label": label,
            "cases_sha256": _sha256_file(cases_path or DEFAULT_CASES),
            "rules_sha256": _sha256_file(rules_path or RULES_PATH),
            "code_sha": _current_code_sha(),
        },
        "rule_count": len(rules),
        "case_count": len(cases),
        "positive_case_count": positive_cases,
        "paraphrase_case_count": paraphrase_cases,
        "negative_case_count": neg_total,
        "overall": {
            "expected_total": total_expected,
            "tp_total": total_tp,
            "recall": round(overall_recall, 4),
            "paraphrase_recall": round(paraphrase_recall, 4),
            "high_risk_expected": high_expected,
            "high_risk_tp": high_tp,
            "high_risk_recall": round(high_recall, 4),
            "negative_fp_cases": neg_fp,
            "negative_fp_rate": round(negative_fp_rate, 4),
            "negative_unattributed_cases": negative_unattributed,
            "forbidden_hits": forbidden_hits_total,
            "strict_fp_total": total_strict_fp,
            "operational_fp_total": total_operational_fp,
            "allowed_extra_hits_total": sum(len(x["rules"]) for x in allowed_extra_hits),
            "precision": round(precision_strict, 4),
            "precision_strict": round(precision_strict, 4),
            "precision_operational": round(precision_operational, 4),
            "allowed_extra_hits": allowed_extra_hits,
        },
        "thresholds": {
            "min_rules": min_rules,
            "min_recall": min_recall,
            "min_high_risk_recall": min_high_risk_recall,
            "max_negative_fp": max_negative_fp,
            "min_precision": min_precision,
            "min_negative_per_rule": min_negative_per_rule,
            "require_all_rules_covered": require_all_rules_covered,
        },
        "uncovered_rules": uncovered_rules,
        "negative_coverage_gaps": under_negative_rules,
        "must_not_match": forbidden_hits_total,
        "must_not_match_failures": must_not_match_failures,
        "checks": checks,
        "rules": [per_rule[r.id] for r in rules],
        "failures": failures,
    }


def _print_report(result: dict[str, Any], *, verbose: bool = False) -> None:
    print(f"[eval:{result['label']}] cases={result['case_count']} rules={result['rule_count']}")
    print(f"{'rule':<6} {'scen':<7} {'sev':<7} {'sup':>4} {'neg':>3} {'pred':>5} {'tp':>3} {'fp':>3} {'recall':>7} {'prec':>7}")
    for st in result["rules"]:
        recall = f"{st['recall']:.3f}" if st["recall"] is not None else "   -  "
        prec = f"{st['precision']:.3f}" if st["precision"] is not None else "   -  "
        print(
            f"{st['rule_id']:<6} {st['scenario']:<7} {st['severity']:<7} "
            f"{st['support']:>4} {st['negative_support']:>3} "
            f"{st['predicted']:>5} {st['tp']:>3} {st['fp']:>3} {recall:>7} {prec:>7}"
        )
    ov = result["overall"]
    print("overall:")
    print(f"  recall={ov['recall']:.4f} ({ov['tp_total']}/{ov['expected_total']})")
    print(f"  paraphrase_recall={ov['paraphrase_recall']:.4f}")
    print(f"  high_risk_recall={ov['high_risk_recall']:.4f} ({ov['high_risk_tp']}/{ov['high_risk_expected']})")
    print(
        f"  negative_fp_rate={ov['negative_fp_rate']:.4f} "
        f"({ov['negative_fp_cases']}/{result['negative_case_count']}) forbidden_hits={ov['forbidden_hits']}"
    )
    print(
        f"  precision_strict={ov.get('precision_strict', ov['precision']):.4f} "
        f"precision_operational={ov.get('precision_operational', ov['precision']):.4f} "
        f"allowed_extra_hits={ov.get('allowed_extra_hits_total', 0)}"
    )
    if result["uncovered_rules"]:
        print(f"  uncovered_rules: {','.join(result['uncovered_rules'])}")
    if result["negative_coverage_gaps"]:
        print(f"  negative_coverage_gaps: {','.join(result['negative_coverage_gaps'])}")
    if ov["negative_unattributed_cases"]:
        print(f"  negative_unattributed_cases: {len(ov['negative_unattributed_cases'])}")
    prov = result.get("provenance", {})
    if prov:
        print(
            f"  provenance: label={prov.get('label')} cases_sha256={prov.get('cases_sha256')} "
            f"rules_sha256={prov.get('rules_sha256')} code_sha={prov.get('code_sha')}"
        )
    if result["failures"]:
        print(f"failure cases: {len(result['failures'])}")
        for f in result["failures"]:
            print(
                f"  {f['case_id']} [{f['type']}] missing={f['missing']} "
                f"unexpected={f['unexpected']} forbidden={f['forbidden_hits']}"
            )
    print(f"checks: {result['checks']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=str(DEFAULT_CASES), help="评测集 JSONL 路径")
    parser.add_argument("--rules", default=str(RULES_PATH), help="规则库 JSON 路径")
    parser.add_argument("--json-out", default="", help="将完整指标写入 JSON 文件")
    parser.add_argument("--min-recall", type=float, default=0.90)
    parser.add_argument("--min-high-risk-recall", type=float, default=0.95)
    parser.add_argument("--max-negative-fp", type=float, default=0.10)
    parser.add_argument("--min-precision", type=float, default=0.85)
    parser.add_argument("--min-negative-per-rule", type=int, default=1)
    parser.add_argument(
        "--require-all-rules-covered",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="要求每条规则至少 1 条正例（默认开）",
    )
    parser.add_argument("--label", choices=["dev", "holdout"], default="dev")
    parser.add_argument("--verbose", action="store_true", help="输出全部失败 case 与逐规则明细")
    args = parser.parse_args(argv)

    try:
        result = evaluate(
            args.cases,
            rules_path=args.rules,
            min_recall=args.min_recall,
            min_high_risk_recall=args.min_high_risk_recall,
            max_negative_fp=args.max_negative_fp,
            min_precision=args.min_precision,
            min_negative_per_rule=args.min_negative_per_rule,
            require_all_rules_covered=args.require_all_rules_covered,
            label=args.label,
        )
    except (EvalDataError, ValueError) as exc:
        print(f"eval error: {exc}", file=sys.stderr)
        return 2

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_report(result, verbose=args.verbose)
    return 0 if result["checks"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
