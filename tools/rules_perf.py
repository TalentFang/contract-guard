#!/usr/bin/env python3
"""M2 C 线规则安全性能门禁（方案 v1.1 §3.4 对齐版）。

固定系统上限：MAX_TEXT_CHARS=200000，MAX_BLOCK_CHARS=50000。
对 5 类 worst-case 200000 字输入运行全部 69 条规则：
- 每条输入由独立子进程执行，整次全量硬超时 10.0s（父进程按进程组 kill）；
- 单规则单次 match 在独立 fork 子进程中执行，硬超时 2.0s（超时 kill 并记录）；
- 单规则 50ms 仅软告警；
- 记录每规则/全量耗时、最慢规则与最慢单次运行并输出报告；
- 任意硬超时、规则未跑全或超限时非 0 退出，并打印最慢规则/耗时。
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import MAX_BLOCK_CHARS, MAX_TEXT_CHARS  # noqa: E402
from app.parse import PageText  # noqa: E402
from app.rules import load_rules, match_rules  # noqa: E402
from app.split import split_clauses  # noqa: E402

DEFAULT_MAX_CHARS = MAX_TEXT_CHARS
DEFAULT_MAX_BLOCK_CHARS = MAX_BLOCK_CHARS
SOFT_RULE_SECONDS = 0.05
HARD_RULE_SECONDS = 2.0
HARD_TOTAL_SECONDS = 10.0
REQUIRED_RULE_COUNT = 69
SLOWEST_TOP_N = 5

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
    """构造 5 类长度不超过 max_chars 的病态输入（默认 200000 全量级）。"""
    if max_chars < 100:
        raise ValueError("max_chars 过小")
    if max_chars > MAX_TEXT_CHARS:
        raise ValueError(f"max_chars 不能超过系统固定上限 {MAX_TEXT_CHARS}")
    half = max_chars // 2
    return {
        "repeat_a": "a" * max_chars,
        # 长空白/制表：覆盖清理/切分路径，长度仍达上限
        "long_whitespace": "押金" + (" \t" * ((max_chars - 4) // 2)) + "不退",
        # 重复标点 .?-（无句末句号，覆盖长句切分）
        "repeat_punct": (".?-" * (max_chars // 3 + 1))[:max_chars],
        # 嵌套否定 + 长句（规则否定语境回溯面）
        "nested_negation": _fit("不" * half + "承担赔偿责任" * (half // 6 + 1), max_chars),
        # 中文关键词堆叠（最高规则命中候选密度）
        "keyword_stress": _fit(_STRESS_PHRASE, max_chars),
    }


def _child_run_rule(conn: Any, clauses: Any, rule: Any) -> None:
    started = time.perf_counter()
    try:
        match_rules(clauses, scenario=rule.scenario, rules=[rule])
        elapsed = time.perf_counter() - started
        conn.send(("ok", elapsed, None))
    except BaseException as exc:  # noqa: BLE001
        elapsed = time.perf_counter() - started
        try:
            conn.send(("error", elapsed, f"{type(exc).__name__}: {exc}"))
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _run_rule_isolated(
    rule: Any, clauses: Any, *, hard_rule_seconds: float, sample: str
) -> dict[str, Any]:
    """在独立 fork 子进程运行单规则 match；超过 hard_rule_seconds 立即 kill。"""
    ctx = mp.get_context("fork")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_child_run_rule, args=(child_conn, clauses, rule))
    started = time.perf_counter()
    process.start()
    child_conn.close()
    timed_out = not parent_conn.poll(max(0.0, hard_rule_seconds))
    status = "timeout"
    seconds = hard_rule_seconds
    error: str | None = f"单规则超过 {hard_rule_seconds}s 硬超时，子进程已 kill"
    if timed_out:
        if process.is_alive():
            process.kill()
        process.join(0.5)
    else:
        try:
            status, seconds, error = parent_conn.recv()
        except EOFError:
            status = "error"
            seconds = time.perf_counter() - started
            error = "规则子进程未返回结果"
        process.join(0.5)
        if process.is_alive():
            process.kill()
            process.join(0.2)
    try:
        parent_conn.close()
    except Exception:  # noqa: BLE001
        pass
    return {
        "rule_id": rule.id,
        "sample": sample,
        "seconds": round(float(seconds), 6),
        "ms": round(float(seconds) * 1000, 3),
        "status": status,
        "error": error,
    }


def _write_progress(progress_path: str | None, entry: dict[str, Any]) -> None:
    if not progress_path:
        return
    with open(progress_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()


def run_worker_sample(
    sample_name: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    soft_rule_seconds: float = SOFT_RULE_SECONDS,
    hard_rule_seconds: float = HARD_RULE_SECONDS,
    hard_total_seconds: float = HARD_TOTAL_SECONDS,
    progress_path: str | None = None,
) -> dict[str, Any]:
    """单个 worst-case 输入的独立子进程主体（69 条规则逐条 fork 硬超时）。"""
    started_total = time.perf_counter()
    rules = load_rules()
    raw_samples = build_worst_case_samples(max_chars)
    if sample_name not in raw_samples:
        raise ValueError(f"未知样本 {sample_name!r}")
    text = raw_samples[sample_name]
    clauses = split_clauses([PageText(page_no=1, text=text, source="text")])

    rule_results: list[dict[str, Any]] = []
    hard_violations: list[dict[str, Any]] = []
    soft_warnings: list[dict[str, Any]] = []
    stopped_for_total = False
    for idx, rule in enumerate(rules, start=1):
        result = _run_rule_isolated(
            rule, clauses, hard_rule_seconds=hard_rule_seconds, sample=sample_name
        )
        rule_results.append(result)
        if result["status"] != "ok" or result["seconds"] > hard_rule_seconds:
            hard_violations.append(result)
        elif result["seconds"] > soft_rule_seconds:
            soft_warnings.append(result)
        elapsed_total = time.perf_counter() - started_total
        _write_progress(
            progress_path,
            {
                "sample": sample_name,
                "index": idx,
                "rule_id": rule.id,
                "seconds": result["seconds"],
                "ms": result["ms"],
                "status": result["status"],
                "error": result["error"],
                "total_elapsed_seconds": round(elapsed_total, 6),
            },
        )
        if elapsed_total > hard_total_seconds:
            stopped_for_total = True
            break

    full_pass_seconds = time.perf_counter() - started_total
    slowest_rules = sorted(
        rule_results, key=lambda item: item["seconds"], reverse=True
    )[:SLOWEST_TOP_N]
    tested_ids = {item["rule_id"] for item in rule_results}
    checks = {
        "all_69_rules_tested": len(rules) == REQUIRED_RULE_COUNT
        and len(rule_results) == REQUIRED_RULE_COUNT
        and tested_ids == {rule.id for rule in rules},
        "no_rule_hard_violations": len(hard_violations) == 0,
        "full_pass_under_hard_total": (
            not stopped_for_total
            and len(rule_results) == len(rules)
            and full_pass_seconds <= hard_total_seconds
        ),
    }
    checks["passed"] = all(checks.values())
    return {
        "sample": sample_name,
        "max_text_chars": max_chars,
        "max_block_chars": DEFAULT_MAX_BLOCK_CHARS,
        "chars": len(text),
        "clauses": len(clauses),
        "rule_count": len(rules),
        "rules_tested": len(rule_results),
        "full_pass_seconds": round(full_pass_seconds, 6),
        "timed_out": stopped_for_total,
        "soft_rule_threshold_ms": round(soft_rule_seconds * 1000, 3),
        "hard_rule_threshold_ms": round(hard_rule_seconds * 1000, 3),
        "hard_total_threshold_seconds": hard_total_seconds,
        "soft_warnings": sorted(soft_warnings, key=lambda x: x["seconds"], reverse=True),
        "hard_violations": sorted(hard_violations, key=lambda x: x["seconds"], reverse=True),
        "slowest_rules": slowest_rules,
        "per_rule_seconds": {
            item["rule_id"]: item["seconds"] for item in rule_results
        },
        "rule_results": rule_results,
        "checks": checks,
    }


def _read_progress_entries(progress_path: Path, sample_name: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not progress_path.exists():
        return entries
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("sample") == sample_name:
            entries.append(item)
    return entries


def _timeout_sample_result(
    sample_name: str,
    *,
    max_chars: int,
    hard_total_seconds: float,
    progress_path: Path,
) -> dict[str, Any]:
    entries = _read_progress_entries(progress_path, sample_name)
    results = [
        {
            "rule_id": entry.get("rule_id"),
            "sample": sample_name,
            "seconds": float(entry.get("seconds") or 0.0),
            "ms": float(entry.get("ms") or 0.0),
            "status": entry.get("status") or "unknown",
            "error": entry.get("error"),
        }
        for entry in entries
    ]
    tested_ids = {item["rule_id"] for item in results if item.get("rule_id")}
    last = entries[-1] if entries else None
    return {
        "sample": sample_name,
        "max_text_chars": max_chars,
        "max_block_chars": DEFAULT_MAX_BLOCK_CHARS,
        "chars": max_chars,
        "clauses": 0,
        "rule_count": REQUIRED_RULE_COUNT,
        "rules_tested": len(results),
        "full_pass_seconds": round(hard_total_seconds, 6),
        "timed_out": True,
        "soft_warnings": [],
        "hard_violations": [
            {
                "sample": sample_name,
                "status": "total_timeout",
                "seconds": round(hard_total_seconds, 6),
                "limit_seconds": hard_total_seconds,
                "last_rule": last.get("rule_id") if last else None,
                "error": f"全量 69 规则一次输入超过 {hard_total_seconds}s，进程组已 kill",
            }
        ],
        "slowest_rules": sorted(
            results, key=lambda item: item["seconds"], reverse=True
        )[:SLOWEST_TOP_N],
        "per_rule_seconds": {item["rule_id"]: item["seconds"] for item in results},
        "rule_results": results,
        "checks": {
            "all_69_rules_tested": len(results) == REQUIRED_RULE_COUNT
            and tested_ids == {item["rule_id"] for item in results if item["rule_id"]},
            "no_rule_hard_violations": False,
            "full_pass_under_hard_total": False,
            "passed": False,
        },
    }


def run_benchmark(
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    soft_rule_seconds: float = SOFT_RULE_SECONDS,
    hard_rule_seconds: float = HARD_RULE_SECONDS,
    hard_total_seconds: float = HARD_TOTAL_SECONDS,
    progress_path: str | None = None,
    samples: list[str] | None = None,
) -> dict[str, Any]:
    """父进程：每个 worst-case 输入起独立子进程，10s 硬超时按进程组 kill。"""
    names = list(build_worst_case_samples(max_chars).keys())
    if samples:
        unknown = [name for name in samples if name not in names]
        if unknown:
            raise ValueError(f"未知样本: {unknown}")
        names = list(samples)
    started_wall = time.perf_counter()
    if progress_path:
        Path(progress_path).write_text("", encoding="utf-8")
    tmp_dir = Path(tempfile.mkdtemp(prefix="rules-perf-"))
    sample_results: list[dict[str, Any]] = []
    sample_timeouts: list[str] = []
    aggregate_hard_violations: list[dict[str, Any]] = []
    aggregate_soft_warnings: list[dict[str, Any]] = []

    for index, name in enumerate(names):
        sample_json = tmp_dir / f"sample-{index}-{name}.json"
        sample_progress = Path(progress_path) if progress_path else tmp_dir / f"progress-{index}-{name}.jsonl"
        if not progress_path and sample_progress.exists():
            sample_progress.unlink()
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker-sample",
            name,
            "--max-chars",
            str(max_chars),
            "--soft-rule-ms",
            str(soft_rule_seconds * 1000),
            "--hard-rule-ms",
            str(hard_rule_seconds * 1000),
            "--hard-total-seconds",
            str(hard_total_seconds),
            "--json-out",
            str(sample_json),
        ]
        if progress_path:
            cmd.extend(["--progress-out", str(progress_path)])
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=max(0.0, hard_total_seconds))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()

        if timed_out:
            sample_result = _timeout_sample_result(
                name,
                max_chars=max_chars,
                hard_total_seconds=hard_total_seconds,
                progress_path=sample_progress,
            )
            sample_timeouts.append(name)
        elif sample_json.exists():
            try:
                sample_result = json.loads(sample_json.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                sample_result = _timeout_sample_result(
                    name,
                    max_chars=max_chars,
                    hard_total_seconds=hard_total_seconds,
                    progress_path=sample_progress,
                )
                sample_result["timed_out"] = True
                sample_result["hard_violations"] = [
                    {
                        "sample": name,
                        "status": "worker_error",
                        "error": f"读取 worker 输出失败: {exc}; exit={proc.returncode}; stderr={stderr[-1000:]}",
                    }
                ]
                sample_result["checks"]["passed"] = False
        else:
            sample_result = _timeout_sample_result(
                name,
                max_chars=max_chars,
                hard_total_seconds=hard_total_seconds,
                progress_path=sample_progress,
            )
            sample_result["timed_out"] = True
            sample_result["status"] = "worker_error"
            sample_result["checks"]["passed"] = False
            sample_result["hard_violations"] = [
                {
                    "sample": name,
                    "status": "worker_error",
                    "error": f"worker 未生成 JSON; exit={proc.returncode}; stdout={stdout[-1000:]}; stderr={stderr[-1000:]}",
                }
            ]
        # 统一累计本样本的硬超时/软告警（包括 worker 内单规则超时）
        aggregate_hard_violations.extend(sample_result.get("hard_violations", []))
        aggregate_soft_warnings.extend(sample_result.get("soft_warnings", []))
        sample_results.append(sample_result)

    wall_seconds = time.perf_counter() - started_wall
    runs: list[dict[str, Any]] = []
    rule_totals: dict[str, float] = {}
    rule_run_counts: dict[str, int] = {}
    for sample_result in sample_results:
        for item in sample_result.get("rule_results", []):
            run = {
                "rule_id": item.get("rule_id"),
                "sample": sample_result["sample"],
                "seconds": float(item.get("seconds") or 0.0),
                "ms": float(item.get("ms") or 0.0),
                "status": item.get("status", "unknown"),
                "error": item.get("error"),
            }
            runs.append(run)
            rule_id = run["rule_id"]
            if rule_id:
                rule_totals[rule_id] = rule_totals.get(rule_id, 0.0) + run["seconds"]
                rule_run_counts[rule_id] = rule_run_counts.get(rule_id, 0) + 1

    aggregated = [
        {
            "rule_id": rule_id,
            "total_seconds": round(total, 6),
            "total_ms": round(total * 1000, 3),
            "runs": rule_run_counts.get(rule_id, 0),
        }
        for rule_id, total in rule_totals.items()
    ]
    aggregated.sort(key=lambda item: item["total_seconds"], reverse=True)
    slowest_runs = sorted(runs, key=lambda item: item["seconds"], reverse=True)
    slowest_rule = (
        aggregated[0]
        if aggregated
        else {"rule_id": None, "total_seconds": 0.0, "total_ms": 0.0, "runs": 0}
    )
    slowest_single_run = (
        slowest_runs[0]
        if slowest_runs
        else {"rule_id": None, "sample": None, "seconds": 0.0, "ms": 0.0, "status": "none"}
    )

    full_passes = [float(s.get("full_pass_seconds") or 0.0) for s in sample_results]
    total_seconds = sum(full_passes)
    checks = {
        "system_text_limit_fixed": (
            max_chars == MAX_TEXT_CHARS
            and DEFAULT_MAX_BLOCK_CHARS == MAX_BLOCK_CHARS
            and max_chars <= MAX_TEXT_CHARS
        ),
        "hard_rule_limit_policy": 0 < hard_rule_seconds <= HARD_RULE_SECONDS,
        "hard_total_limit_policy": 0 < hard_total_seconds <= HARD_TOTAL_SECONDS,
        "all_69_rules_tested": len(sample_results) == len(names)
        and all(
            s.get("rule_count") == REQUIRED_RULE_COUNT
            and s.get("rules_tested") == REQUIRED_RULE_COUNT
            and s.get("checks", {}).get("all_69_rules_tested") is True
            for s in sample_results
        ),
        "slowest_run_under_hard_rule": (
            len(aggregate_hard_violations) == 0
            and len(runs) == len(names) * REQUIRED_RULE_COUNT
            and all(
                run["status"] == "ok" and run["seconds"] <= hard_rule_seconds
                for run in runs
            )
        ),
        "total_under_hard_limit": (
            len(sample_timeouts) == 0
            and all(
                not s.get("timed_out", False)
                and float(s.get("full_pass_seconds") or 0.0) <= hard_total_seconds
                and s.get("checks", {}).get("full_pass_under_hard_total") is True
                for s in sample_results
            )
            and 0 < hard_total_seconds <= HARD_TOTAL_SECONDS
        ),
    }
    checks["passed"] = all(checks.values())

    output_samples: list[dict[str, Any]] = []
    for s in sample_results:
        output_samples.append(
            {
                "name": s["sample"],
                "chars": s.get("chars"),
                "clauses": s.get("clauses"),
                "rules_tested": s.get("rules_tested"),
                "full_pass_seconds": s.get("full_pass_seconds"),
                "timed_out": bool(s.get("timed_out", False)),
                "slowest_rules": s.get("slowest_rules", []),
                "per_rule_seconds": s.get("per_rule_seconds", {}),
                "checks": s.get("checks", {}),
            }
        )

    report = {
        "max_text_chars": max_chars,
        "max_block_chars": DEFAULT_MAX_BLOCK_CHARS,
        "samples": output_samples,
        "rule_count": REQUIRED_RULE_COUNT,
        "rule_runs": len(runs),
        "expected_rule_runs": REQUIRED_RULE_COUNT * len(names),
        "total_seconds": round(total_seconds, 6),
        "wall_seconds": round(wall_seconds, 6),
        "soft_rule_threshold_ms": round(soft_rule_seconds * 1000, 3),
        "hard_rule_threshold_ms": round(hard_rule_seconds * 1000, 3),
        "hard_rule_threshold_seconds": hard_rule_seconds,
        "hard_total_threshold_seconds": hard_total_seconds,
        "slowest_rule": {
            "rule_id": slowest_rule.get("rule_id"),
            "total_seconds": slowest_rule.get("total_seconds", 0.0),
            "total_ms": slowest_rule.get("total_ms", 0.0),
            "runs": slowest_rule.get("runs", 0),
        },
        "slowest_single_run": slowest_single_run,
        "slowest_rules": aggregated[:SLOWEST_TOP_N],
        "slowest_runs": slowest_runs[:SLOWEST_TOP_N],
        "per_rule_total_seconds": {
            rule_id: round(total, 6) for rule_id, total in sorted(rule_totals.items())
        },
        "soft_warnings": sorted(
            aggregate_soft_warnings, key=lambda item: item.get("seconds", 0.0), reverse=True
        ),
        "hard_violations": aggregate_hard_violations,
        "sample_timeouts": sample_timeouts,
        "checks": checks,
    }
    return report


def _print_summary(report: dict[str, Any]) -> None:
    slow = report.get("slowest_rule", {})
    slowest_run = report.get("slowest_single_run", {})
    print(
        f"[rules-perf] rules={report.get('rule_count')} runs={report.get('rule_runs')}/"
        f"{report.get('expected_rule_runs')} total={report.get('total_seconds', 0):.3f}s "
        f"wall={report.get('wall_seconds', 0):.3f}s "
        f"slowest_rule={slow.get('rule_id')} ({slow.get('total_ms', 0):.1f}ms total) "
        f"slowest_run={slowest_run.get('rule_id')}@{slowest_run.get('sample')} "
        f"({slowest_run.get('ms', 0):.1f}ms) checks={report.get('checks')}"
    )
    print(
        f"[rules-perf] slowest_rules={report.get('slowest_rules')}"
    )
    if report.get("soft_warnings"):
        print(
            f"[rules-perf] soft warnings (>{report.get('soft_rule_threshold_ms', 0):.0f}ms): "
            f"{report['soft_warnings'][:10]}",
            file=sys.stderr,
        )
    if report.get("hard_violations") or report.get("sample_timeouts"):
        print(
            f"[rules-perf] hard violations: {report.get('hard_violations')}; "
            f"sample_timeouts={report.get('sample_timeouts')}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--progress-out", default="")
    parser.add_argument("--soft-rule-ms", type=float, default=SOFT_RULE_SECONDS * 1000)
    parser.add_argument("--hard-rule-ms", type=float, default=HARD_RULE_SECONDS * 1000)
    parser.add_argument("--hard-total-seconds", type=float, default=HARD_TOTAL_SECONDS)
    parser.add_argument("--samples", default="", help="逗号分隔的样本子集（默认全部 5 类）")
    parser.add_argument("--worker-sample", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    progress = args.progress_out or None
    max_chars = args.max_chars
    soft_rule_seconds = args.soft_rule_ms / 1000
    hard_rule_seconds = args.hard_rule_ms / 1000
    hard_total_seconds = args.hard_total_seconds

    if args.worker_sample:
        try:
            sample_result = run_worker_sample(
                args.worker_sample,
                max_chars=max_chars,
                soft_rule_seconds=soft_rule_seconds,
                hard_rule_seconds=hard_rule_seconds,
                hard_total_seconds=hard_total_seconds,
                progress_path=progress,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[rules-perf-worker] error: {exc}", file=sys.stderr)
            return 2
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(sample_result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return 0 if sample_result.get("checks", {}).get("passed") else 1

    try:
        report = run_benchmark(
            max_chars=max_chars,
            soft_rule_seconds=soft_rule_seconds,
            hard_rule_seconds=hard_rule_seconds,
            hard_total_seconds=hard_total_seconds,
            progress_path=progress,
            samples=[item.strip() for item in args.samples.split(",") if item.strip()]
            or None,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[rules-perf] error: {exc}", file=sys.stderr)
        return 2
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    _print_summary(report)
    return 0 if report["checks"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
