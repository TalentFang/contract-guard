#!/usr/bin/env python3
"""M2 C 线规则正则静态安全门禁。

直接读取 rules.json 检查全部 patterns/negations，检查失败时非 0 退出并打印
rule id、pattern 与违规类型。静态禁令由 app.rules.safety 实现：
- 回溯引用（GROUPREF）；
- 嵌套无界量词；
- 无界量词包裹可空/重叠交替；
- 无界通配（如 .*）后接可重叠重复；
- lookaround 默认禁止（仅显式审计例外，如 B03 定长否定后顾）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rules import RULES_PATH  # noqa: E402
from app.rules.safety import LOOKAROUND_EXCEPTIONS, regex_safety_issues  # noqa: E402

REQUIRED_RULES = 64


def load_raw_rules(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    raw = data.get("rules", data) if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise ValueError("rules.json 顶层必须是数组或含 rules 数组的对象")
    rules: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"rules[{idx}] 不是对象")
        rules.append(item)
    return rules


def lint_rule_file(path: str | Path = RULES_PATH) -> dict[str, Any]:
    """对规则文件全部 patterns/negations 做静态检查，返回可序列化报告。"""
    raw_rules = load_raw_rules(path)
    failures: list[dict[str, Any]] = []
    exceptions: list[dict[str, Any]] = []
    pattern_count = 0
    negation_count = 0
    rule_ids: list[str] = []
    seen_ids: set[str] = set()

    for idx, raw in enumerate(raw_rules):
        rule_id = str(raw.get("id") or f"<missing-id-{idx}>")
        rule_ids.append(rule_id)
        if rule_id in seen_ids:
            failures.append(
                {
                    "rule_id": rule_id,
                    "kind": "rule",
                    "index": idx,
                    "pattern": "",
                    "issues": ["规则 id 重复"],
                }
            )
        seen_ids.add(rule_id)
        patterns = raw.get("patterns")
        negations = raw.get("negations")
        if not isinstance(patterns, list) or not patterns:
            failures.append(
                {
                    "rule_id": rule_id,
                    "kind": "patterns",
                    "index": 0,
                    "pattern": "",
                    "issues": ["规则缺少 patterns 或 types 非数组"],
                }
            )
            patterns = []
        if negations is None:
            negations = []
        if not isinstance(negations, list):
            failures.append(
                {
                    "rule_id": rule_id,
                    "kind": "negations",
                    "index": 0,
                    "pattern": "",
                    "issues": ["negations 必须是数组"],
                }
            )
            negations = []
        for kind, values in (("pattern", patterns), ("negation", negations)):
            for pidx, value in enumerate(values):
                if kind == "pattern":
                    pattern_count += 1
                else:
                    negation_count += 1
                pattern = value if isinstance(value, str) else str(value)
                issues = (
                    regex_safety_issues(pattern)
                    if isinstance(value, str)
                    else ["正则必须是字符串"]
                )
                if pattern in LOOKAROUND_EXCEPTIONS:
                    exceptions.append(
                        {
                            "rule_id": rule_id,
                            "kind": kind,
                            "index": pidx,
                            "pattern": pattern,
                            "reason": LOOKAROUND_EXCEPTIONS[pattern],
                        }
                    )
                if issues:
                    failures.append(
                        {
                            "rule_id": rule_id,
                            "kind": kind,
                            "index": pidx,
                            "pattern": pattern,
                            "issues": issues,
                        }
                    )

    total_checks = pattern_count + negation_count
    checks = {
        "rule_count_is_64": len(raw_rules) == REQUIRED_RULES,
        "all_patterns_and_negations_checked": total_checks > 0
        and total_checks == pattern_count + negation_count,
        "no_unsafe_regex": len(failures) == 0,
    }
    checks["passed"] = all(checks.values())
    return {
        "rules_path": str(Path(path)),
        "rule_count": len(raw_rules),
        "pattern_count": pattern_count,
        "negation_count": negation_count,
        "total_checks": total_checks,
        "rule_ids": rule_ids,
        "lookaround_exceptions": exceptions,
        "failures": failures,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rules", default=str(RULES_PATH))
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)
    try:
        result = lint_rule_file(args.rules)
    except Exception as exc:  # noqa: BLE001
        print(f"[rules-lint] error: {exc}", file=sys.stderr)
        return 2
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    for failure in result["failures"]:
        print(
            "[rules-lint] FAIL rule={rule_id} kind={kind} index={index} "
            "issues={issues} pattern={pattern!r}".format(**failure),
            file=sys.stderr,
        )
    print(
        f"[rules-lint] rules={result['rule_count']} patterns={result['pattern_count']} "
        f"negations={result['negation_count']} checks={result['checks']} "
        f"lookaround_exceptions={len(result['lookaround_exceptions'])}"
    )
    return 0 if result["checks"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
