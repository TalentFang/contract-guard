#!/usr/bin/env python3
"""M2 C 线规则安全基准（P1 硬超时门禁）。

用覆盖全部 64 条规则的病态输入（a^n、长空白、重复标点、嵌套否定、关键词堆叠）
在最大合同长度（Settings.max_text_chars，默认 200000）级别下逐规则运行
``match_rules``，记录单次最慢规则并输出 JSON。

规则：
- 单规则 50ms 仅作为告警（soft_rule_ms），写入报告不直接失败；
- 单规则单样本硬上限 hard_rule_seconds（默认 0.5s），总运行硬上限
  hard_total_seconds（默认 15s），超出即非零退出；测试另以子进程 timeout 强杀兜底。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.parse import PageText  # noqa: E402
from app.rules import load_rules, match_rules  # noqa: E402
from app.split import split_clauses  # noqa: E402

DEFAULT_MAX_CHARS = int(Settings.model_fields["max_text_chars"].default)
SOFT_RULE_SECONDS = 0.05
HARD_RULE_SECONDS = 0.5
HARD_TOTAL_SECONDS = 15.0

_STRESS_PHRASE = (
    "押金不退不承担赔偿责任最终解释权自动续费试用期社保公积金包过保证就业"
    "人身伤害概不负责遗失不赔分期贷款退款违约金"
)


def _fit(text: str, max_chars: int) -> str:
    if len(text) >= max_chars:
        return text[:max_chars]
    if not text:
        return "a" * max_chars
    repeats = max_chars // len(text) + 1
    return (text * repeats)[:max_chars]


def build_worst_case_samples(max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, str]:
    """构造长度不超过 max_chars 的病态样本（每种都是全量级规模）。"""
    if max_chars < 100:
        raise ValueError("max_chars 过小")
    half = max_chars // 2
    return {
        "repeat_a": "a" * max_chars,
        # 长空白：归一化会去空白，仍保留到总上限以覆盖清理/切分路径
        "long_whitespace": "押金" + (" " * (max_chars - 4)) + "不退",
        # 重复标点（无句末标点，触发连续 _cut_long）
        "repeat_punct": "，" * max_chars,
        # 嵌套否定 + 长句（规则否定语境回溯面）
        "nested_negation": _fit("不" * half + "承担赔偿责任" * (half // 6 + 1), max_chars),
        # 关键词堆叠（最高规则命中候选密度）
        "keyword_stress": _fit(_STRESS_PHRASE, max_chars),
    }


def run_benchmark(
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    soft_rule_seconds: float = SOFT_RULE_SECONDS,
    hard_rule_seconds: float = HARD_RULE_SECONDS,
    hard_total_seconds: float = HARD_TOTAL_SECONDS,
    progress_path: str | None = None,
) -> dict[str, Any]:
    rules = load_rules()
    raw_samples = build_worst_case_samples(max_chars)
    prepared: list[tuple[str, int, int]] = []  # name, chars, clause_count
    sample_clauses = {}
    for name, text in raw_samples.items():
        clauses = split_clauses([PageText(page_no=1, text=text, source="text")])
        sample_clauses[name] = clauses
        prepared.append((name, len(text), len(clauses)))

    progress = []
    rule_totals: dict[str, float] = {r.id: 0.0 for r in rules}
    slowest_run = {"rule_id": None, "sample": None, "seconds": 0.0}
    soft_warnings: list[dict[str, Any]] = []
    hard_violations: list[dict[str, Any]] = []
    total_start = time.perf_counter()
    for idx, rule in enumerate(rules, start=1):
        rule_start = time.perf_counter()
        for name, _chars, _count in prepared:
            run_start = time.perf_counter()
            match_rules(sample_clauses[name], scenario=rule.scenario, rules=[rule])
            elapsed = time.perf_counter() - run_start
            run_info = {
                "rule_id": rule.id,
                "sample": name,
                "seconds": round(elapsed, 6),
                "ms": round(elapsed * 1000, 3),
            }
            if elapsed > slowest_run["seconds"]:
                slowest_run = run_info
            if elapsed > soft_rule_seconds:
                soft_warnings.append(run_info)
            if elapsed > hard_rule_seconds:
                hard_violations.append(run_info)
        rule_elapsed = time.perf_counter() - rule_start
        rule_totals[rule.id] = rule_elapsed
        if progress_path:
            entry = {
                "index": idx,
                "rule_id": rule.id,
                "seconds": round(rule_elapsed, 6),
                "total_elapsed_seconds": round(time.perf_counter() - total_start, 6),
            }
            progress.append(entry)
            # 逐行追加，进程被硬超时杀掉时仍能知道最后执行的规则
            with open(progress_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    total_seconds = time.perf_counter() - total_start
    slowest_rule_id = max(rule_totals, key=rule_totals.get) if rule_totals else None
    slowest_rule_total = rule_totals.get(slowest_rule_id, 0.0) if slowest_rule_id else 0.0
    soft_warnings.sort(key=lambda item: item["seconds"], reverse=True)
    hard_violations.sort(key=lambda item: item["seconds"], reverse=True)
    checks = {
        "all_64_rules_tested": len(rules) == 64 and set(rule_totals) == {r.id for r in rules},
        "slowest_run_under_hard_rule": slowest_run["seconds"] <= hard_rule_seconds,
        "total_under_hard_limit": total_seconds <= hard_total_seconds,
    }
    checks["passed"] = all(checks.values())
    return {
        "max_text_chars": max_chars,
        "samples": [
            {"name": name, "chars": chars, "clauses": count}
            for name, chars, count in prepared
        ],
        "rule_count": len(rules),
        "rule_runs": len(rules) * len(prepared),
        "total_seconds": round(total_seconds, 6),
        "soft_rule_threshold_ms": round(soft_rule_seconds * 1000, 3),
        "hard_rule_threshold_ms": round(hard_rule_seconds * 1000, 3),
        "hard_total_threshold_seconds": hard_total_seconds,
        "slowest_rule": {
            "rule_id": slowest_rule_id,
            "total_seconds": round(slowest_rule_total, 6),
            "total_ms": round(slowest_rule_total * 1000, 3),
        },
        "slowest_single_run": slowest_run,
        "per_rule_total_seconds": {
            rid: round(sec, 6) for rid, sec in sorted(rule_totals.items())
        },
        "soft_warnings": soft_warnings,
        "hard_violations": hard_violations,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--progress-out", default="")
    parser.add_argument("--soft-rule-ms", type=float, default=SOFT_RULE_SECONDS * 1000)
    parser.add_argument("--hard-rule-ms", type=float, default=HARD_RULE_SECONDS * 1000)
    parser.add_argument(
        "--hard-total-seconds", type=float, default=HARD_TOTAL_SECONDS
    )
    args = parser.parse_args(argv)
    progress = args.progress_out or None
    if progress:
        Path(progress).write_text("", encoding="utf-8")
    try:
        result = run_benchmark(
            max_chars=args.max_chars,
            soft_rule_seconds=args.soft_rule_ms / 1000,
            hard_rule_seconds=args.hard_rule_ms / 1000,
            hard_total_seconds=args.hard_total_seconds,
            progress_path=progress,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"rule safety bench error: {exc}", file=sys.stderr)
        return 2
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    slow = result["slowest_rule"]
    print(
        f"[rule-safety] rules={result['rule_count']} runs={result['rule_runs']} "
        f"total={result['total_seconds']:.3f}s slowest_rule={slow['rule_id']} "
        f"({slow['total_ms']:.1f}ms total; slowest run {result['slowest_single_run']['ms']:.1f}ms "
        f"{result['slowest_single_run']['rule_id']}@{result['slowest_single_run']['sample']}) "
        f"checks={result['checks']}"
    )
    if result["soft_warnings"]:
        print(
            f"[rule-safety] soft warnings (>{result['soft_rule_threshold_ms']:.0f}ms): "
            f"{result['soft_warnings']}",
            file=sys.stderr,
        )
    if result["hard_violations"]:
        print(f"[rule-safety] hard violations: {result['hard_violations']}", file=sys.stderr)
    return 0 if result["checks"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
