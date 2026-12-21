#!/usr/bin/env python3
"""本地管理 CLI：兑换码批次发放、列表、作废、CSV 导出、统计与审计查询。

只通过受保护的管理 API（/api/v1/admin/...）访问后端，不直接读数据库；
口令只从 CG_ADMIN_TOKEN 环境变量或权限为 0600/0400 的 --token-file 读取，
不接受命令行 --token（避免进入 shell 历史/进程列表）。
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import io
import json
import os
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_HTTP = 3

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
STATUSES = ("unused", "used", "expired", "voided")
AUDIT_ACTIONS = ("create_batch", "void_codes", "void_batch", "redeem", "export")


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Context:
    def __init__(self, api_base: str, token: str, json_output: bool) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.json_output = json_output


def _die(message: str, code: int = EXIT_USAGE) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return code


def _mask_code(code: str) -> str:
    if len(code) <= 7:
        return "…" + code[-2:]
    return f"{code[:3]}…{code[-4:]}"


def _new_common_parent() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--api-base", default=argparse.SUPPRESS)
    common.add_argument("--token-file", default=argparse.SUPPRESS)
    common.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS
    )
    return common


def _build_parser() -> argparse.ArgumentParser:
    common = _new_common_parent()
    parser = argparse.ArgumentParser(
        prog="redeem_admin.py",
        description="合同避坑审查 M2 发码管理 CLI（只调用管理 API）",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_issue = sub.add_parser("issue", parents=[common], help="批量生成本地兑换码批次")
    p_issue.add_argument("--count", type=int, default=1)
    p_issue.add_argument("--expires-days", type=int, default=None)
    p_issue.add_argument("--note", default=None)
    p_issue.add_argument("--batch-name", default=None)
    p_issue.add_argument("--batch-note", default=None)
    p_issue.add_argument("--source", default=None)
    p_issue.add_argument("--out", default=None)
    p_issue.add_argument("--force", action="store_true")

    p_batches = sub.add_parser("batches", parents=[common], help="批次列表")
    p_batches.add_argument("--limit", type=int, default=20)
    p_batches.add_argument("--offset", type=int, default=0)

    p_batch = sub.add_parser("batch", parents=[common], help="批次详情")
    p_batch.add_argument("batch_id")

    p_list = sub.add_parser("list", parents=[common], help="兑换码列表（仅掩码）")
    p_list.add_argument("--batch-id", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--offset", type=int, default=0)

    p_void = sub.add_parser("void", parents=[common], help="作废单个/多个码或整个批次")
    p_void.add_argument("--code", dest="codes", nargs="+", action="extend", default=None)
    p_void.add_argument("--batch", dest="batch_id", default=None)
    p_void.add_argument("--reason", default=None)
    p_void.add_argument("--yes", action="store_true")

    p_export = sub.add_parser("export", parents=[common], help="导出兑换码 CSV（完整码）")
    p_export.add_argument("--out", required=True)
    p_export.add_argument("--batch-id", default=None)
    p_export.add_argument("--status", default=None)
    p_export.add_argument("--force", action="store_true")

    p_stats = sub.add_parser("stats", parents=[common], help="汇总统计")
    p_stats.add_argument("--batch-id", default=None)

    p_audit = sub.add_parser("audit", parents=[common], help="审计日志查询")
    p_audit.add_argument("--action", default=None)
    p_audit.add_argument("--batch-id", default=None)
    p_audit.add_argument("--limit", type=int, default=50)
    p_audit.add_argument("--offset", type=int, default=0)

    return parser


def _validate_api_base(api_base: str) -> str:
    parsed = urllib.parse.urlparse(api_base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("--api-base / CG_ADMIN_API_BASE 必须是合法 http(s) 地址")
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and hostname not in LOCAL_HOSTS:
        raise ValueError("非本地管理 API 必须使用 https（拒绝明文 http 传输口令）")
    return api_base


def _load_token(token_file: str | None) -> str:
    if token_file:
        try:
            mode = stat.S_IMODE(os.stat(token_file).st_mode)
        except OSError as exc:
            raise ValueError(f"无法读取 token 文件：{token_file}") from exc
        if mode not in (0o600, 0o400):
            raise ValueError("token 文件权限必须为 0600 或 0400")
        try:
            with open(token_file, "r", encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise ValueError(f"无法读取 token 文件：{token_file}") from exc
    else:
        token = os.environ.get("CG_ADMIN_TOKEN", "").strip()
    if not token:
        raise ValueError("未配置管理口令：请设置 CG_ADMIN_TOKEN 或使用 --token-file（0600/0400）")
    return token


def _api_request(
    ctx: Context,
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
    raw: bool = False,
):
    query = urllib.parse.urlencode(
        {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    )
    url = f"{ctx.api_base}{path}" + (f"?{query}" if query else "")
    data = None
    headers = {"X-Admin-Token": ctx.token, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            if raw:
                return payload
            if not payload:
                return {}
            try:
                return json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApiError(0, "管理接口返回了非 JSON 响应") from None
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw_body = exc.read()
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict):
                detail = str(parsed.get("detail") or "")
        except Exception:
            detail = ""
        detail = detail[:200] if detail else "请求失败"
        raise ApiError(exc.code, detail) from None
    except urllib.error.URLError:
        raise ApiError(0, "无法连接管理接口，请检查 --api-base 与服务状态") from None
    except TimeoutError:
        raise ApiError(0, "管理接口请求超时，请稍后重试") from None
    except OSError:
        raise ApiError(0, "管理接口连接异常，请检查 --api-base 与服务状态") from None


def _preflight_output(path: str, *, force: bool) -> None:
    if os.path.isdir(path):
        raise ValueError(f"输出路径是目录：{path}")
    if os.path.lexists(path) and not force:
        raise ValueError(f"文件已存在：{path}（如需覆盖请加 --force）")
    parent = os.path.dirname(os.path.abspath(path)) or "."
    if not os.path.isdir(parent):
        raise ValueError(f"输出目录不存在：{parent}")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise ValueError(f"输出目录不可写：{parent}")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("写入返回 0 字节")
        view = view[written:]


def _probe_disk_space(fd: int) -> None:
    """API 调用前实际写入并回收预留空间，尽早暴露 ENOSPC/配额/只读文件系统。"""
    _write_all(fd, b"\0" * (256 * 1024))
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)


class _OutputReservation:
    """CLI 发码输出预占：在调用发码 API 前完成路径锁、临时/最终文件创建与落盘探测。

    - 同路径并发通过 .<name>.redeem-admin.lock 的 flock 独占，后到者在 API 前失败；
    - 非 --force 用 O_EXCL 预占最终路径；--force 写同目录 0600 临时文件后原子替换；
    - 任何准备/确认/API 失败都会关闭并清理预占文件，避免建了批次却丢完整码。
    """

    def __init__(self, path: str, *, force: bool) -> None:
        self.path = path
        self.force = force
        self.fd: int | None = None
        self.lock_fd: int | None = None
        self.lock_path: str | None = None
        self.temp_path: str | None = None
        self.created_path: str | None = None

    def prepare(self) -> "_OutputReservation":
        if os.path.isdir(self.path):
            raise ValueError(f"输出路径是目录：{self.path}")
        if os.path.lexists(self.path) and not self.force:
            raise ValueError(f"文件已存在：{self.path}（如需覆盖请加 --force）")
        parent = os.path.dirname(os.path.abspath(self.path)) or "."
        if not os.path.isdir(parent):
            raise ValueError(f"输出目录不存在：{parent}")
        base = os.path.basename(os.path.abspath(self.path))
        lock_path = os.path.join(parent, f".{base}.redeem-admin.lock")
        try:
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise ValueError(f"输出目录不可写：{parent}") from exc
        self.lock_fd = lock_fd
        self.lock_path = lock_path
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # 锁被其他进程持有：只关闭本进程 fd，绝不 unlink 对方的锁文件
            try:
                os.close(lock_fd)
            except OSError:
                pass
            self.lock_fd = None
            self.lock_path = None
            raise ValueError(f"输出文件正在被另一个进程写入：{self.path}") from exc
        try:
            if os.path.isdir(self.path):
                raise IsADirectoryError(self.path)
            if self.force:
                fd, temp_path = tempfile.mkstemp(
                    prefix=f".{base}.", suffix=".tmp", dir=parent
                )
                self.fd = fd
                self.temp_path = temp_path
            else:
                fd = os.open(
                    self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                self.fd = fd
                self.created_path = self.path
            os.fchmod(self.fd, 0o600)
            _probe_disk_space(self.fd)
        except FileExistsError as exc:
            self.cleanup()
            raise ValueError(f"文件已存在：{self.path}（如需覆盖请加 --force）") from exc
        except OSError as exc:
            self.cleanup()
            raise ValueError(f"无法写入文件：{self.path}") from exc
        return self

    def commit(self, content: bytes) -> None:
        if self.fd is None:
            raise RuntimeError("输出预占尚未就绪")
        try:
            _write_all(self.fd, content)
            os.fsync(self.fd)
            os.close(self.fd)
            self.fd = None
            if self.force:
                assert self.temp_path is not None
                os.replace(self.temp_path, self.path)
                self.temp_path = None
            else:
                self.created_path = None
        except OSError as exc:
            self.cleanup()
            raise ValueError(f"写入文件失败：{self.path}") from exc
        self._release_lock()

    def _release_lock(self) -> None:
        if self.lock_path is not None:
            try:
                os.unlink(self.lock_path)
            except OSError:
                pass
            self.lock_path = None
        if self.lock_fd is not None:
            try:
                os.close(self.lock_fd)
            except OSError:
                pass
            self.lock_fd = None

    def cleanup(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        for attr in ("temp_path", "created_path"):
            path = getattr(self, attr)
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                setattr(self, attr, None)
        self._release_lock()


def _write_private(path: str, content: bytes, *, force: bool) -> None:
    if os.path.isdir(path):
        raise ValueError(f"输出路径是目录：{path}")
    if os.path.exists(path) and not force:
        raise ValueError(f"文件已存在：{path}（如需覆盖请加 --force）")
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_TRUNC if force else os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ValueError(f"无法写入文件：{path}") from exc
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
    except OSError as exc:
        raise ValueError(f"写入文件失败：{path}") from exc


def _private_csv(header: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if value < low or value > high:
        raise ValueError(f"{name} 必须在 {low}..{high} 之间")


def _check_status(value: str | None) -> None:
    if value and value not in STATUSES:
        raise ValueError("status 仅支持 unused/used/expired/voided")


def _cmd_issue(ctx: Context, args: argparse.Namespace) -> int:
    _check_range("--count", args.count, 1, 200)
    if args.expires_days is not None:
        _check_range("--expires-days", args.expires_days, 1, 365)
    # 所有 --out/TTY/确认/路径校验/文件预占必须在调用发码 API 之前完成，
    # 避免批次已创建但完整码丢失。
    out_path = args.out
    reservation: _OutputReservation | None = None
    try:
        if out_path:
            reservation = _OutputReservation(out_path, force=args.force).prepare()
        else:
            if not sys.stdin.isatty():
                raise ValueError(
                    "未指定 --out：完整兑换码不会打印到终端，请用 --out FILE 保存为 0600 文件"
                )
            out_path = "redeem-codes.csv"
            _preflight_output(out_path, force=args.force)
            answer = (
                input(f"未指定 --out：将完整兑换码写入 {out_path}（权限 0600）？[y/N]: ")
                .strip()
                .lower()
            )
            if answer not in ("y", "yes"):
                raise ValueError("已取消：未保存完整兑换码（未调用发码接口）")
            reservation = _OutputReservation(out_path, force=args.force).prepare()
        body: dict = {"count": args.count}
        for key, value in (
            ("note", args.note),
            ("batch_name", args.batch_name),
            ("batch_note", args.batch_note),
            ("source", args.source),
            ("expires_days", args.expires_days),
        ):
            if value is not None:
                body[key] = value
        data = _api_request(ctx, "POST", "/api/v1/admin/redeem-codes", body=body)
        codes = list(data.get("codes") or [])
        batch_id = str(data.get("batch_id") or "")
        csv_bytes = _private_csv(
            ["code", "batch_id", "batch_name", "note", "created_at", "expires_at"],
            [
                [
                    code,
                    batch_id,
                    str(data.get("batch_name") or ""),
                    args.note or "",
                    str(data.get("created_at") or ""),
                    str(data.get("expires_at") or ""),
                ]
                for code in codes
            ],
        )
        reservation.commit(csv_bytes)
        reservation = None
    finally:
        if reservation is not None:
            reservation.cleanup()
    masked = [_mask_code(code) for code in codes]
    if ctx.json_output:
        print(
            json.dumps(
                {
                    "batch_id": batch_id,
                    "batch_name": data.get("batch_name"),
                    "count": len(codes),
                    "created_at": data.get("created_at"),
                    "expires_at": data.get("expires_at"),
                    "codes": masked,
                    "out": out_path,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"batch_id: {batch_id}")
        print(f"batch_name: {data.get('batch_name')}")
        print(f"count: {len(codes)}")
        print(f"created_at: {data.get('created_at')}")
        print(f"expires_at: {data.get('expires_at')}")
        print("codes: " + ", ".join(masked))
        print(f"saved: {out_path} (0600)")
    return EXIT_OK


def _cmd_batches(ctx: Context, args: argparse.Namespace) -> int:
    _check_range("--limit", args.limit, 1, 200)
    if args.offset < 0:
        raise ValueError("--offset 不能为负数")
    data = _api_request(
        ctx,
        "GET",
        "/api/v1/admin/batches",
        params={"limit": args.limit, "offset": args.offset},
    )
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(f"total: {data.get('total', 0)}")
        for item in data.get("items", []):
            counts = item.get("counts", {})
            print(
                f"{item.get('id')}  {item.get('name') or ''}  "
                f"unused={counts.get('unused', 0)} used={counts.get('used', 0)} "
                f"expired={counts.get('expired', 0)} voided={counts.get('voided', 0)}"
            )
    return EXIT_OK


def _cmd_batch(ctx: Context, args: argparse.Namespace) -> int:
    batch_id = urllib.parse.quote(args.batch_id, safe="")
    data = _api_request(ctx, "GET", f"/api/v1/admin/batches/{batch_id}")
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        counts = data.get("counts", {})
        print(f"id: {data.get('id')}")
        print(f"name: {data.get('name') or ''}")
        print(f"note: {data.get('note') or ''}")
        print(f"source: {data.get('source') or ''}")
        print(f"created_by: {data.get('created_by') or ''}")
        print(f"created_at: {data.get('created_at')}")
        print(f"expires_at: {data.get('expires_at')}")
        print(
            "counts: "
            f"unused={counts.get('unused', 0)} used={counts.get('used', 0)} "
            f"expired={counts.get('expired', 0)} voided={counts.get('voided', 0)} "
            f"total={counts.get('total', 0)}"
        )
        print(f"used_rate: {data.get('used_rate', 0)}")
    return EXIT_OK


def _cmd_list(ctx: Context, args: argparse.Namespace) -> int:
    _check_range("--limit", args.limit, 1, 200)
    if args.offset < 0:
        raise ValueError("--offset 不能为负数")
    _check_status(args.status)
    data = _api_request(
        ctx,
        "GET",
        "/api/v1/admin/redeem-codes",
        params={
            "batch_id": args.batch_id,
            "status": args.status,
            "limit": args.limit,
            "offset": args.offset,
        },
    )
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(f"total: {data.get('total', 0)}")
        for item in data.get("items", []):
            print(
                f"{item.get('masked_code')}  {item.get('status')}  "
                f"{item.get('batch_id')}  {item.get('note') or ''}"
            )
    return EXIT_OK


def _cmd_void(ctx: Context, args: argparse.Namespace) -> int:
    if bool(args.codes) == bool(args.batch_id):
        raise ValueError("必须且只能指定 --code 或 --batch 之一")
    if args.batch_id:
        if not args.yes:
            raise ValueError("作废整个批次需要显式加 --yes 确认")
        batch_id = urllib.parse.quote(args.batch_id, safe="")
        data = _api_request(
            ctx,
            "POST",
            f"/api/v1/admin/batches/{batch_id}/void",
            body={"reason": args.reason},
        )
        if ctx.json_output:
            print(json.dumps(data, ensure_ascii=False))
        else:
            print(f"batch_id: {data.get('batch_id')}")
            print(f"voided_count: {data.get('voided_count', 0)}")
            print(f"skipped_used_count: {data.get('skipped_used_count', 0)}")
        return EXIT_OK
    data = _api_request(
        ctx,
        "POST",
        "/api/v1/admin/redeem-codes/void",
        body={"codes": list(args.codes), "reason": args.reason},
    )
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(f"voided_count: {data.get('voided_count', 0)}")
        print(f"skipped_count: {data.get('skipped_count', 0)}")
        if data.get("voided"):
            print("voided: " + ", ".join(str(x) for x in data["voided"]))
        if data.get("skipped"):
            print("skipped: " + ", ".join(str(x) for x in data["skipped"]))
    return EXIT_OK


def _cmd_export(ctx: Context, args: argparse.Namespace) -> int:
    _check_status(args.status)
    _preflight_output(args.out, force=args.force)
    content = _api_request(
        ctx,
        "GET",
        "/api/v1/admin/redeem-codes/export",
        params={"batch_id": args.batch_id, "status": args.status},
        raw=True,
    )
    _write_private(args.out, content, force=args.force)
    text = content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    row_count = max(0, len(rows) - 1)
    if ctx.json_output:
        print(
            json.dumps(
                {"out": args.out, "rows": row_count, "bytes": len(content)},
                ensure_ascii=False,
            )
        )
    else:
        print(f"saved: {args.out} (0600)")
        print(f"rows: {row_count}")
    return EXIT_OK


def _cmd_stats(ctx: Context, args: argparse.Namespace) -> int:
    data = _api_request(
        ctx, "GET", "/api/v1/admin/stats", params={"batch_id": args.batch_id}
    )
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        by_status = data.get("by_status", {})
        print(f"total: {data.get('total', 0)}")
        print(
            "by_status: "
            f"unused={by_status.get('unused', 0)} used={by_status.get('used', 0)} "
            f"expired={by_status.get('expired', 0)} voided={by_status.get('voided', 0)}"
        )
        print(f"redeemed_rate: {data.get('redeemed_rate', 0)}")
        print(f"expiring_7d: {data.get('expiring_7d', 0)}")
        print(f"batches: {data.get('batches', {}).get('total', 0)}")
    return EXIT_OK


def _cmd_audit(ctx: Context, args: argparse.Namespace) -> int:
    _check_range("--limit", args.limit, 1, 200)
    if args.offset < 0:
        raise ValueError("--offset 不能为负数")
    if args.action and args.action not in AUDIT_ACTIONS:
        raise ValueError("--action 参数无效")
    data = _api_request(
        ctx,
        "GET",
        "/api/v1/admin/audit",
        params={
            "action": args.action,
            "batch_id": args.batch_id,
            "limit": args.limit,
            "offset": args.offset,
        },
    )
    if ctx.json_output:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(f"total: {data.get('total', 0)}")
        for item in data.get("items", []):
            print(
                f"{item.get('created_at')}  {item.get('action')}  "
                f"actor={item.get('actor')} batch={item.get('batch_id') or '-'} "
                f"entity={item.get('entity_type') or '-'}/{item.get('entity_id') or '-'} "
                f"detail={json.dumps(item.get('detail'), ensure_ascii=False)}"
            )
    return EXIT_OK


def _dispatch(ctx: Context, args: argparse.Namespace) -> int:
    handlers = {
        "issue": _cmd_issue,
        "batches": _cmd_batches,
        "batch": _cmd_batch,
        "list": _cmd_list,
        "void": _cmd_void,
        "export": _cmd_export,
        "stats": _cmd_stats,
        "audit": _cmd_audit,
    }
    return handlers[args.command](ctx, args)


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    # 提前拦截命令行口令参数，避免 argparse 报错时把值回显到终端/日志
    for arg in raw_args:
        if arg == "--token" or arg.startswith("--token="):
            return _die(
                "不接受命令行 --token（会进入 shell 历史）；请使用 CG_ADMIN_TOKEN 环境变量或 --token-file",
                EXIT_USAGE,
            )
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        api_base = _validate_api_base(
            getattr(args, "api_base", None)
            or os.environ.get("CG_ADMIN_API_BASE")
            or "http://127.0.0.1:8000"
        )
        token = _load_token(getattr(args, "token_file", None))
        ctx = Context(api_base, token, bool(getattr(args, "json_output", False)))
        return _dispatch(ctx, args)
    except ValueError as exc:
        return _die(str(exc), EXIT_USAGE)
    except ApiError as exc:
        if exc.status:
            return _die(f"管理接口错误 (HTTP {exc.status})：{exc.message}", EXIT_HTTP)
        return _die(exc.message, EXIT_HTTP)


if __name__ == "__main__":
    sys.exit(main())
