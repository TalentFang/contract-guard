#!/usr/bin/env python3
"""M2 发布门禁：校验 dev + holdout 评测报告及 provenance。

要求：
  - dev / holdout 两份报告均存在、JSON 合法、label 正确且 checks.passed=true；
  - provenance 字段完整（label/input_cases_sha256/rules_sha256/code_sha/dirty,
    timestamp 或 time）；两份报告 rules_sha256 与 code_sha 对齐；
  - 可选 --holdout-sha256 / --rules-sha256 / --code-sha 必须与报告一致；
  - holdout 至少 128 例、rule_count>=69 且每条规则至少有 1 条正例与 1 条负例；
  - must_not_match_zero 必须为 true；
  - provenance.dirty 为 true 时默认拒绝，只有显式 --allow-dirty 才允许（仍要求已记录）。
不允许 skip 路径；任何不满足返回非 0 并输出原因。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

HOLDOUT_MIN_CASES = 128
MIN_RULES = 69


def _resolve_expected_sha(value: str) -> str:
    raw_value = value.strip()
    if not raw_value:
        raise ValueError("期望 SHA-256 不能为空")
    path = Path(raw_value)
    if path.is_file():
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
        match = re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", raw)
        if match:
            return match.group(0).lower()
        import hashlib

        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    if re.fullmatch(r"[0-9a-fA-F]{64}", raw_value):
        return raw_value.lower()
    raise ValueError(f"无法解析期望 SHA-256: {raw_value!r}")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"报告不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"报告不是合法 JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"报告顶层必须是 JSON 对象: {path}")
    return data


def _provenance(report: dict[str, Any], name: str, reasons: list[str]) -> dict[str, Any]:
    prov = report.get("provenance")
    if not isinstance(prov, dict):
        reasons.append(f"{name}: 缺少 provenance 对象")
        return {}
    if prov.get("label") != report.get("label"):
        reasons.append(f"{name}: provenance.label 与报告 label 不一致")
    cases_sha = prov.get("input_cases_sha256") or prov.get("cases_sha256")
    if not isinstance(cases_sha, str) or not cases_sha:
        reasons.append(f"{name}: provenance 缺少 input_cases_sha256")
    if not isinstance(prov.get("rules_sha256"), str) or not prov.get("rules_sha256"):
        reasons.append(f"{name}: provenance 缺少 rules_sha256")
    code_sha = prov.get("code_sha")
    if not isinstance(code_sha, str) or not code_sha or code_sha == "unknown":
        reasons.append(f"{name}: provenance.code_sha 缺失或为 unknown")
    if not isinstance(prov.get("dirty"), bool):
        reasons.append(f"{name}: provenance.dirty 必须为布尔值")
    if not (prov.get("timestamp") or prov.get("time")):
        reasons.append(f"{name}: provenance 缺少 timestamp/time")
    return prov


def gate_reports(
    dev_report: dict[str, Any],
    holdout_report: dict[str, Any],
    *,
    holdout_sha256: str | None = None,
    rules_sha256: str | None = None,
    code_sha: str | None = None,
    allow_dirty: bool = False,
    min_holdout_cases: int = HOLDOUT_MIN_CASES,
    min_rules: int = MIN_RULES,
) -> tuple[bool, list[str], dict[str, Any]]:
    """返回 (是否通过, 失败原因列表, 诊断信息)。"""
    reasons: list[str] = []
    if dev_report.get("label") != "dev":
        reasons.append(f"dev 报告 label 必须为 dev，实际 {dev_report.get('label')!r}")
    if holdout_report.get("label") != "holdout":
        reasons.append(
            f"holdout 报告 label 必须为 holdout，实际 {holdout_report.get('label')!r}"
        )
    for name, report in (("dev", dev_report), ("holdout", holdout_report)):
        checks = report.get("checks")
        if not isinstance(checks, dict):
            reasons.append(f"{name}: 缺少 checks")
        elif checks.get("passed") is not True:
            reasons.append(f"{name}: checks.passed 不为 true")
        if report.get("must_not_match", 0) != 0 or (
            isinstance(checks, dict) and checks.get("must_not_match_zero") is not True
        ):
            reasons.append(f"{name}: must_not_match 必须为 0 且 must_not_match_zero=true")

    dev_prov = _provenance(dev_report, "dev", reasons)
    holdout_prov = _provenance(holdout_report, "holdout", reasons)
    dev_rules_sha = dev_prov.get("rules_sha256")
    holdout_rules_sha = holdout_prov.get("rules_sha256")
    if dev_rules_sha and holdout_rules_sha and dev_rules_sha != holdout_rules_sha:
        reasons.append(
            "dev 与 holdout 报告的 rules_sha256 不一致: "
            f"{dev_rules_sha} != {holdout_rules_sha}"
        )
    dev_code_sha = dev_prov.get("code_sha")
    holdout_code_sha = holdout_prov.get("code_sha")
    if dev_code_sha and holdout_code_sha and dev_code_sha != holdout_code_sha:
        reasons.append(
            f"dev 与 holdout 报告的 code_sha 不一致: {dev_code_sha} != {holdout_code_sha}"
        )
    holdout_cases_sha = holdout_prov.get("input_cases_sha256") or holdout_prov.get(
        "cases_sha256"
    )

    expected_holdout_sha = None
    if holdout_sha256:
        try:
            expected_holdout_sha = _resolve_expected_sha(holdout_sha256)
        except ValueError as exc:
            reasons.append(str(exc))
        else:
            if expected_holdout_sha != holdout_cases_sha:
                reasons.append(
                    "holdout 报告 input_cases_sha256 与期望 SHA 不匹配: "
                    f"expected={expected_holdout_sha} actual={holdout_cases_sha}"
                )
    expected_rules_sha = None
    if rules_sha256:
        try:
            expected_rules_sha = _resolve_expected_sha(rules_sha256)
        except ValueError as exc:
            reasons.append(str(exc))
        else:
            if expected_rules_sha != holdout_rules_sha:
                reasons.append(
                    "holdout 报告 rules_sha256 与期望 SHA 不匹配: "
                    f"expected={expected_rules_sha} actual={holdout_rules_sha}"
                )
            if expected_rules_sha != dev_rules_sha:
                reasons.append(
                    "dev 报告 rules_sha256 与期望 SHA 不匹配: "
                    f"expected={expected_rules_sha} actual={dev_rules_sha}"
                )
    expected_code_sha = code_sha.strip().lower() if code_sha else None
    if expected_code_sha:
        for name, actual in (("dev", dev_code_sha), ("holdout", holdout_code_sha)):
            if not actual or actual.lower() != expected_code_sha:
                reasons.append(
                    f"{name} 报告 code_sha 与期望 SHA 不匹配: "
                    f"expected={expected_code_sha} actual={actual}"
                )

    dirty_recorded = all(
        isinstance(p.get("dirty"), bool) for p in (dev_prov, holdout_prov) if p
    )
    dirty_any = any(
        isinstance(p.get("dirty"), bool) and p.get("dirty")
        for p in (dev_prov, holdout_prov)
        if p
    )
    if dirty_any and not allow_dirty:
        reasons.append("报告 provenance 标记 dirty=true；默认拒绝，需显式 --allow-dirty")
    if not dirty_recorded:
        reasons.append("报告未记录 provenance.dirty 布尔状态")

    # holdout 覆盖要求
    case_count = holdout_report.get("case_count")
    if not isinstance(case_count, int) or case_count < min_holdout_cases:
        reasons.append(
            f"holdout case_count 不足: 需要>={min_holdout_cases}，实际 {case_count!r}"
        )
    rule_count = holdout_report.get("rule_count")
    if not isinstance(rule_count, int) or rule_count < min_rules:
        reasons.append(f"holdout rule_count 不足: 需要>={min_rules}，实际 {rule_count!r}")
    rules = holdout_report.get("rules")
    if not isinstance(rules, list) or not rules:
        reasons.append("holdout 报告缺少 rules 逐规则统计")
    else:
        positive_gaps = [
            str(r.get("rule_id"))
            for r in rules
            if not isinstance(r, dict) or int(r.get("support") or 0) < 1
        ]
        negative_gaps = [
            str(r.get("rule_id"))
            for r in rules
            if not isinstance(r, dict) or int(r.get("negative_support") or 0) < 1
        ]
        if positive_gaps:
            reasons.append(
                f"holdout 正例覆盖不足（每条规则>=1）: {','.join(positive_gaps)}"
            )
        if negative_gaps:
            reasons.append(
                f"holdout 负例覆盖不足（每条规则>=1）: {','.join(negative_gaps)}"
            )
        if len(rules) < min_rules:
            reasons.append(
                f"holdout 逐规则统计数量不足: 需要>={min_rules}，实际 {len(rules)}"
            )
    coverage = holdout_report.get("holdout_coverage")
    if isinstance(coverage, dict) and coverage.get("ok") is False:
        reasons.append("holdout 报告 holdout_coverage.ok=false")

    diagnostics = {
        "dev_label": dev_report.get("label"),
        "holdout_label": holdout_report.get("label"),
        "holdout_cases_sha256": holdout_cases_sha,
        "rules_sha256": holdout_rules_sha,
        "code_sha": holdout_code_sha,
        "dirty_dev": dev_prov.get("dirty"),
        "dirty_holdout": holdout_prov.get("dirty"),
        "allow_dirty": allow_dirty,
        "holdout_case_count": case_count,
        "holdout_rule_count": rule_count,
    }
    return not reasons, reasons, diagnostics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev-report", required=True, help="dev 评测 JSON 报告")
    parser.add_argument("--holdout-report", required=True, help="holdout 评测 JSON 报告")
    parser.add_argument("--holdout-sha256", default="", help="期望 holdout cases SHA/文件")
    parser.add_argument("--rules-sha256", default="", help="期望 rules.json SHA/文件")
    parser.add_argument("--code-sha", default="", help="期望代码 commit SHA")
    parser.add_argument(
        "--allow-dirty", action="store_true", help="明确允许 provenance.dirty=true"
    )
    parser.add_argument("--min-holdout-cases", type=int, default=HOLDOUT_MIN_CASES)
    parser.add_argument("--min-rules", type=int, default=MIN_RULES)
    args = parser.parse_args(argv)

    try:
        dev_report = _load_json(Path(args.dev_report))
        holdout_report = _load_json(Path(args.holdout_report))
    except (FileNotFoundError, ValueError) as exc:
        print(f"eval gate error: {exc}", file=sys.stderr)
        return 2

    ok, reasons, diagnostics = gate_reports(
        dev_report,
        holdout_report,
        holdout_sha256=args.holdout_sha256 or None,
        rules_sha256=args.rules_sha256 or None,
        code_sha=args.code_sha or None,
        allow_dirty=args.allow_dirty,
        min_holdout_cases=args.min_holdout_cases,
        min_rules=args.min_rules,
    )
    if ok:
        print(
            "eval gate PASS: "
            f"holdout_cases={diagnostics['holdout_case_count']} "
            f"rules={diagnostics['holdout_rule_count']} "
            f"holdout_sha256={diagnostics['holdout_cases_sha256']} "
            f"rules_sha256={diagnostics['rules_sha256']} "
            f"code_sha={diagnostics['code_sha']} "
            f"dirty={diagnostics['dirty_holdout']}"
        )
        return 0
    print("eval gate FAIL:", file=sys.stderr)
    for reason in reasons:
        print(f"  - {reason}", file=sys.stderr)
    print(f"diagnostics={json.dumps(diagnostics, ensure_ascii=False)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
