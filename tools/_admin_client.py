#!/usr/bin/env python3
"""管理端只读工具共享客户端（B 线 analytics_report 使用；A 线审计工具可复用）。

约定：
- 仅从 ADMIN_TOKEN 环境变量或 ADMIN_TOKEN_FILE（权限须为 0600）读取口令；
  不接受命令行 --token（避免进入进程列表/shell history/CI 日志）；
- 不读取/打印任何任务数据，输出只包含 JSON 结果，不打印 token；
- 默认请求本机 http://127.0.0.1:8000，可用 --base 或 ADMIN_API_BASE 覆盖。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def build_url(base: str, path: str, params: dict | None = None) -> str:
    url = base.rstrip("/") + path
    if params:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    return url


def _load_admin_token() -> str:
    token = os.environ.get("ADMIN_TOKEN", "").strip()
    if token:
        return token
    token_file = os.environ.get("ADMIN_TOKEN_FILE", "").strip()
    if token_file:
        try:
            st = os.stat(token_file)
        except OSError as exc:
            raise RuntimeError("无法读取 ADMIN_TOKEN_FILE") from exc
        if st.st_mode & 0o077:
            raise RuntimeError("ADMIN_TOKEN_FILE 权限过宽（应为 0600）")
        try:
            with open(token_file, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise RuntimeError("无法读取 ADMIN_TOKEN_FILE") from exc
        if token:
            return token
    raise RuntimeError("缺少 ADMIN_TOKEN（环境变量或 0600 ADMIN_TOKEN_FILE）")


def request_json(
    base: str,
    path: str,
    *,
    params: dict | None = None,
    timeout: float = 15.0,
) -> dict:
    token = _load_admin_token()
    req = urllib.request.Request(
        build_url(base, path, params),
        headers={"X-Admin-Token": token, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"HTTP {exc.code}: {detail or exc.reason}") from exc


def parse_base(argv: list[str]) -> tuple[str, list[str]]:
    base = os.environ.get("ADMIN_API_BASE", "http://127.0.0.1:8000")
    rest: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--base" and i + 1 < len(argv):
            base = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    return base, rest


def fail(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
    return 2
