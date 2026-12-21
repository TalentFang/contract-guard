#!/usr/bin/env python3
"""管理员埋点查询 CLI：漏斗/汇总（只读，调用 /api/v1/admin/analytics/*）。

用法：
  ADMIN_TOKEN=... python tools/analytics_report.py funnel --from 2026-12-01 --to 2026-12-07 [--daily] [--utm-source xiaohongshu]
  ADMIN_TOKEN=... python tools/analytics_report.py summary --from 2026-12-01 --to 2026-12-07
  python tools/analytics_report.py --help
"""

from __future__ import annotations

import argparse
import json
import sys

from _admin_client import fail, parse_base, request_json


def main(argv: list[str] | None = None) -> int:
    base, rest = parse_base(list(sys.argv[1:] if argv is None else argv))
    parser = argparse.ArgumentParser(description="合同避坑审查 M2 埋点查询（管理员只读）")
    parser.add_argument("--base", help="后端地址（默认 ADMIN_API_BASE 或 http://127.0.0.1:8000）")
    parser.add_argument("--token", help="管理员口令（默认读 ADMIN_TOKEN）")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("funnel", "summary"):
        p = sub.add_parser(name)
        p.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
        p.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD")
        p.add_argument("--source")
        p.add_argument("--utm-source")
        p.add_argument("--utm-medium")
        p.add_argument("--utm-campaign")
        if name == "funnel":
            p.add_argument("--window-days", type=int, default=None)
            p.add_argument("--daily", action="store_true")
    args = parser.parse_args(rest)

    params = {
        "date_from": args.date_from,
        "date_to": args.date_to,
        "source": args.source,
        "utm_source": args.utm_source,
        "utm_medium": args.utm_medium,
        "utm_campaign": args.utm_campaign,
    }
    if args.command == "funnel":
        params["window_days"] = args.window_days
        if args.daily:
            params["daily"] = "1"
    try:
        data = request_json(base, f"/api/v1/admin/analytics/{args.command}", token=args.token, params=params)
    except Exception as exc:  # noqa: BLE001
        return fail(str(exc))

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"区间 {data['range']['from']} ~ {data['range']['to']}  K={data['min_cohort_size']}")
    if args.command == "funnel":
        print(f"窗口 {data['window_days']} 天")
        for step in data["steps"]:
            users = "抑制" if step["users"] is None else step["users"]
            raw = "" if step["raw_users"] is None else f" (raw {step['raw_users']})"
            conv = "" if step["conversion_from_visit"] is None else f" 累计转化 {step['conversion_from_visit']:.1%}"
            print(f"  {step['step']:<16} {step['label']:<6} {users}{raw}{conv}")
        if data.get("suppressed_cells"):
            print(f"已抑制 {data['suppressed_cells']} 个小样本单元（涉及 {data['suppressed_visit_users']} 名用户）")
        if "daily" in data:
            print("按日：")
            for day in data["daily"]:
                visit = "抑制" if day["visit_users"] is None else day["visit_users"]
                print(f"  {day['date']}  visit={visit}  suppressed={day['suppressed']}")
    else:
        print(f"事件总数 {data['total_events']}  匿名用户 {data['unique_users']}")
        print("按事件：")
        for name, bucket in data["by_name"].items():
            if bucket["suppressed"]:
                print(f"  {name:<16} 抑制")
            else:
                print(f"  {name:<16} events={bucket['events']} users={bucket['users']}")
        print("按来源：")
        for name, bucket in data["by_source"].items():
            print(f"  {name:<12} " + ("抑制" if bucket["suppressed"] else f"events={bucket['events']} users={bucket['users']}"))
        print("Top UTM：")
        for item in data["top_utm"]:
            if item["suppressed"]:
                print(f"  {item['utm_source']}/{item['utm_medium']}/{item['utm_campaign']} 抑制")
            else:
                print(f"  {item['utm_source']}/{item['utm_medium']}/{item['utm_campaign']} events={item['events']} users={item['users']}")
        if data.get("suppressed_cells"):
            print(f"已抑制 {data['suppressed_cells']} 个小样本单元（涉及 {data['suppressed_users']} 名用户）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
