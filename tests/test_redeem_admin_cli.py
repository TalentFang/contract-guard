"""M2 A 线：tools/redeem_admin.py 本地管理 CLI 测试（不联网，mock urlopen）。"""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import os
import stat
import urllib.error
import urllib.request
from pathlib import Path

import pytest

CLI_PATH = Path(__file__).resolve().parents[1] / "tools" / "redeem_admin.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("redeem_admin_cli", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


cli = _load_cli()
BASE = "http://127.0.0.1:8000"
TOKEN = "tok-very-secret-12345"


class FakeResponse:
    def __init__(self, payload: bytes, headers: dict | None = None):
        self.payload = payload
        self.headers = headers or {}

    def read(self) -> bytes:
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def token_file(tmp_path):
    path = tmp_path / "admin.token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


@pytest.fixture()
def fake_api(monkeypatch):
    requests: list[dict] = []
    responses: list[FakeResponse | Exception] = []

    def fake_urlopen(req, timeout=30):
        requests.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "headers": dict(req.headers),
                "data": req.data,
                "timeout": timeout,
            }
        )
        if not responses:
            raise AssertionError("unexpected urlopen call")
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return requests, responses


def _json_response(data: dict) -> FakeResponse:
    return FakeResponse(json.dumps(data, ensure_ascii=False).encode("utf-8"))


def test_cli_rejects_command_line_token_without_echoing(capsys):
    for argv in (
        ["issue", "--token", "SUPER_SECRET_TOKEN"],
        ["issue", f"--token={'SUPER_SECRET_TOKEN'}"],
    ):
        assert cli.main(argv) == 2
        captured = capsys.readouterr()
        assert "不接受命令行 --token" in captured.err
        assert "SUPER_SECRET_TOKEN" not in captured.err + captured.out
        assert captured.out == ""


def test_cli_token_file_permissions_and_missing_token(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.token"
    bad.write_text(TOKEN, encoding="utf-8")
    os.chmod(bad, 0o644)
    monkeypatch.delenv("CG_ADMIN_TOKEN", raising=False)
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "0600" in err and TOKEN not in err

    # 权限 0400 可读
    os.chmod(bad, 0o400)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _json_response({"total": 0, "items": []}))
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(bad)]) == 0
    capsys.readouterr()

    assert cli.main(["batches", "--api-base", BASE]) == 2
    assert "未配置管理口令" in capsys.readouterr().err


def test_cli_api_base_requires_https_except_loopback(token_file, monkeypatch, capsys):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _json_response({"total": 0, "items": []}))
    assert cli.main(["batches", "--api-base", "http://10.0.0.5:8000", "--token-file", str(token_file)]) == 2
    assert "https" in capsys.readouterr().err
    assert cli.main(["batches", "--api-base", "ftp://127.0.0.1", "--token-file", str(token_file)]) == 2
    capsys.readouterr()
    assert cli.main(["batches", "--api-base", "https://admin.example.com", "--token-file", str(token_file)]) == 0
    capsys.readouterr()


def test_cli_issue_writes_private_csv_and_never_prints_codes(token_file, tmp_path, fake_api, capsys):
    requests, responses = fake_api
    codes = ["CG-" + "A" * 32, "CG-" + "B" * 32]
    responses.append(
        _json_response(
            {
                "batch_id": "B20261221-AAAAAAAA",
                "batch_name": "渠道批",
                "codes": codes,
                "count": 2,
                "created_at": "2026-12-21T16:00:00",
                "expires_at": "2027-01-20T16:00:00",
            }
        )
    )
    out = tmp_path / "codes.csv"
    rc = cli.main(
        [
            "issue",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--count",
            "2",
            "--note",
            "单码备注",
            "--batch-name",
            "渠道批",
            "--expires-days",
            "30",
            "--source",
            "manual",
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    rows = list(csv.reader(io.StringIO(out.read_text(encoding="utf-8"), newline="")))
    assert rows[0] == ["code", "batch_id", "batch_name", "note", "created_at", "expires_at"]
    assert [r[0] for r in rows[1:]] == codes
    assert all(r[1] == "B20261221-AAAAAAAA" and r[3] == "单码备注" for r in rows[1:])
    # 终端只显示掩码；不泄露完整码/token
    for code in codes:
        assert code not in captured.out + captured.err
        assert f"CG-…{code[-4:]}" in captured.out
    assert TOKEN not in captured.out + captured.err
    assert "saved:" in captured.out and "0600" in captured.out

    req = requests[0]
    assert req["method"] == "POST"
    assert req["url"] == f"{BASE}/api/v1/admin/redeem-codes"
    assert req["headers"].get("X-admin-token") == TOKEN
    sent = json.loads(req["data"].decode("utf-8"))
    assert sent == {
        "count": 2,
        "note": "单码备注",
        "batch_name": "渠道批",
        "source": "manual",
        "expires_days": 30,
    }

    # 已存在文件拒绝覆盖（未发请求），--force 才覆盖
    responses.append(
        _json_response(
            {
                "batch_id": "B20261221-BBBBBBBB",
                "batch_name": "第二批",
                "codes": [codes[0]],
                "count": 1,
                "created_at": "2026-12-21T16:01:00",
                "expires_at": None,
            }
        )
    )
    assert (
        cli.main(
            ["issue", "--api-base", BASE, "--token-file", str(token_file), "--out", str(out)]
        )
        == 2
    )
    assert "已存在" in capsys.readouterr().err
    assert len(requests) == 1
    assert (
        cli.main(
            [
                "issue",
                "--api-base",
                BASE,
                "--token-file",
                str(token_file),
                "--out",
                str(out),
                "--force",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert len(requests) == 2


def test_cli_issue_without_out_non_tty_refuses_before_api(token_file, monkeypatch, fake_api, capsys):
    requests, responses = fake_api

    class NotTTY(io.StringIO):
        def isatty(self):
            return False

    monkeypatch.setattr("sys.stdin", NotTTY())
    assert cli.main(["issue", "--api-base", BASE, "--token-file", str(token_file)]) == 2
    captured = capsys.readouterr()
    assert "--out" in captured.err
    assert requests == [] and responses == []


def test_cli_issue_tty_cancel_does_not_call_api_or_create_batch(
    token_file, monkeypatch, fake_api, capsys, tmp_path
):
    requests, responses = fake_api

    class TTY(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("sys.stdin", TTY())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["issue", "--api-base", BASE, "--token-file", str(token_file)]) == 2
    captured = capsys.readouterr()
    assert "已取消" in captured.err
    assert requests == [] and responses == []
    assert not (tmp_path / "redeem-codes.csv").exists()


def test_cli_export_private_file_bom_rows_and_overwrite(token_file, tmp_path, fake_api, capsys):
    requests, responses = fake_api
    body = "\ufeffcode,batch_id,batch_name,note,status,created_at,expires_at,used_at,voided_at\r\n" \
           "CG-AAA,B1,批,,unused,2026-12-21T00:00:00,,,\r\n" \
           "CG-BBB,B1,批,,voided,2026-12-21T00:00:00,,,2026-12-21T01:00:00\r\n"
    out = tmp_path / "export.csv"
    responses.append(FakeResponse(body.encode("utf-8")))
    rc = cli.main(
        [
            "export",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--out",
            str(out),
            "--batch-id",
            "B1",
            "--status",
            "voided",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert out.read_bytes() == body.encode("utf-8")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "rows: 2" in captured.out
    assert "CG-AAA" not in captured.out + captured.err
    req = requests[0]
    assert req["method"] == "GET"
    assert req["url"].startswith(f"{BASE}/api/v1/admin/redeem-codes/export?")
    assert "batch_id=B1" in req["url"] and "status=voided" in req["url"]
    assert req["headers"].get("X-admin-token") == TOKEN

    # 不覆盖既有文件；--force 才写
    responses.append(FakeResponse(b"\xef\xbb\xbfcode\r\n"))
    assert (
        cli.main(
            ["export", "--api-base", BASE, "--token-file", str(token_file), "--out", str(out), "--json"]
        )
        == 2
    )
    assert "已存在" in capsys.readouterr().err
    assert len(requests) == 1
    responses.append(FakeResponse(b"\xef\xbb\xbfcode\r\n"))
    assert (
        cli.main(
            [
                "export",
                "--api-base",
                BASE,
                "--token-file",
                str(token_file),
                "--out",
                str(out),
                "--force",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"] == 0 and payload["out"] == str(out)


def test_cli_list_batches_batch_stats_audit_json_and_masking(token_file, fake_api, capsys):
    requests, responses = fake_api
    base_args = ["--api-base", BASE, "--token-file", str(token_file)]
    batches_payload = {"total": 1, "items": [{"id": "B1", "name": "n", "counts": {"unused": 1, "used": 0, "expired": 0, "voided": 0, "total": 1}}]}
    responses.extend(
        [
            _json_response(batches_payload),
            _json_response(batches_payload),
            _json_response({"id": "B1", "name": "n", "note": None, "source": "manual", "created_by": "admin-http", "created_at": "t", "expires_at": None, "counts": {"unused": 1, "used": 0, "expired": 0, "voided": 0, "total": 1}, "used_rate": 0.0}),
            _json_response({"total": 1, "items": [{"masked_code": "CG-…1234", "status": "unused", "batch_id": "B1", "note": "x"}]}),
            _json_response({"total": 1, "by_status": {"unused": 1, "used": 0, "expired": 0, "voided": 0}, "redeemed_rate": 0.0, "expiring_7d": 0, "batches": {"total": 1}}),
            _json_response({"total": 1, "items": [{"action": "create_batch", "actor": "admin-http", "batch_id": "B1", "entity_type": None, "entity_id": None, "detail": {"count": 1, "expires_days": None}, "created_at": "t"}]}),
        ]
    )
    assert cli.main([*base_args, "--json", "batches", "--limit", "10", "--offset", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    # 全局参数放在子命令之后同样生效
    assert cli.main(["batches", *base_args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    # batch detail / list
    assert cli.main(["batch", "B1", *base_args]) == 0
    assert "used_rate:" in capsys.readouterr().out
    assert cli.main([*base_args, "list", "--status", "unused", "--batch-id", "B1"]) == 0
    out = capsys.readouterr().out
    assert "CG-…1234" in out and "total: 1" in out
    assert cli.main([*base_args, "stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["by_status"]["unused"] == 1
    assert cli.main(["audit", *base_args, "--action", "create_batch", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "create_batch"

    urls = [r["url"] for r in requests]
    assert urls[0].startswith(f"{BASE}/api/v1/admin/batches?")
    assert "limit=10" in urls[0] and "offset=0" in urls[0]
    assert urls[1] == f"{BASE}/api/v1/admin/batches?limit=20&offset=0"
    assert urls[2] == f"{BASE}/api/v1/admin/batches/B1"
    assert urls[3].startswith(f"{BASE}/api/v1/admin/redeem-codes?")
    assert "status=unused" in urls[3] and "batch_id=B1" in urls[3]
    assert urls[4] == f"{BASE}/api/v1/admin/stats"
    assert urls[5].startswith(f"{BASE}/api/v1/admin/audit?") and "action=create_batch" in urls[5]


def test_cli_void_codes_and_batch_yes_guard(token_file, fake_api, capsys):
    requests, responses = fake_api
    base = ["--api-base", BASE, "--token-file", str(token_file)]
    # 本地校验：必须二选一；--batch 必须 --yes 且不发请求
    assert cli.main([*base, "void", "--reason", "x"]) == 2
    assert "只能指定" in capsys.readouterr().err
    assert cli.main([*base, "void", "--code", "A", "--batch", "B1"]) == 2
    capsys.readouterr()
    assert cli.main([*base, "void", "--batch", "B1"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert requests == []

    responses.append(_json_response({"voided_count": 1, "skipped_count": 1, "voided": ["CG-…AAAA"], "skipped": ["CG-…BBBB"]}))
    assert cli.main([*base, "void", "--code", "CG-AAAA", "CG-BBBB", "--reason", "活动取消"]) == 0
    out = capsys.readouterr().out
    assert "voided_count: 1" in out and "CG-…AAAA" in out
    req = requests[0]
    assert req["method"] == "POST" and req["url"] == f"{BASE}/api/v1/admin/redeem-codes/void"
    assert json.loads(req["data"].decode()) == {"codes": ["CG-AAAA", "CG-BBBB"], "reason": "活动取消"}

    responses.append(_json_response({"batch_id": "B1", "voided_count": 2, "skipped_used_count": 1}))
    assert cli.main([*base, "void", "--batch", "B1", "--reason", "整批", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "voided_count: 2" in out and "skipped_used_count: 1" in out
    req = requests[1]
    assert req["url"] == f"{BASE}/api/v1/admin/batches/B1/void"
    assert json.loads(req["data"].decode()) == {"reason": "整批"}


def test_cli_local_validation_errors_exit_2_without_http(token_file, fake_api, capsys):
    requests, _ = fake_api
    base = ["--api-base", BASE, "--token-file", str(token_file)]
    cases = [
        [*base, "issue", "--count", "0"],
        [*base, "issue", "--count", "201"],
        [*base, "issue", "--count", "1", "--expires-days", "0"],
        [*base, "issue", "--count", "1", "--expires-days", "366"],
        [*base, "batches", "--limit", "201"],
        [*base, "batches", "--offset", "-1"],
        [*base, "list", "--status", "bogus"],
        [*base, "list", "--limit", "0"],
        [*base, "audit", "--action", "bogus"],
        [*base, "audit", "--limit", "201"],
        [*base, "export", "--out", "x.csv", "--status", "bogus"],
    ]
    for argv in cases:
        assert cli.main(argv) == 2, argv
        assert capsys.readouterr().err.startswith("错误：")
    assert requests == []
    # 不存在的父目录写入失败也是本地错误
    assert cli.main([*base, "export", "--out", "/nonexistent-dir-xyz/x.csv"]) == 2
    capsys.readouterr()


def test_cli_http_error_and_connection_error(token_file, fake_api, capsys):
    _, responses = fake_api
    url = f"{BASE}/api/v1/admin/batches"
    responses.append(
        urllib.error.HTTPError(
            url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"\xe7\xae\xa1\xe7\x90\x86\xe5\x8f\xa3\xe4\xbb\xa4\xe4\xb8\x8d\xe6\xad\xa3\xe7\xa1\xae"}')
        )
    )
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(token_file)]) == 3
    err = capsys.readouterr().err
    assert "HTTP 401" in err and "管理口令不正确" in err and TOKEN not in err

    responses.append(urllib.error.URLError("refused"))
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(token_file)]) == 3
    err = capsys.readouterr().err
    assert "无法连接管理接口" in err and BASE not in err and TOKEN not in err

    # 200 但响应体不是 JSON：友好报错退出 3，不打印原始响应体
    responses.append(FakeResponse(b"<html>upstream secret-body</html>"))
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(token_file)]) == 3
    err = capsys.readouterr().err
    assert "非 JSON" in err and "secret-body" not in err and TOKEN not in err

    # 超时/连接异常：不产生 traceback，退出 3
    responses.append(TimeoutError("timed out"))
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(token_file)]) == 3
    err = capsys.readouterr().err
    assert "超时" in err and "Traceback" not in err and TOKEN not in err

    responses.append(ConnectionResetError("reset"))
    assert cli.main(["batches", "--api-base", BASE, "--token-file", str(token_file)]) == 3
    err = capsys.readouterr().err
    assert "连接异常" in err and "Traceback" not in err and TOKEN not in err


def test_cli_issue_unwritable_directory_does_not_call_api(
    token_file, tmp_path, fake_api, capsys
):
    requests, responses = fake_api
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    try:
        if os.geteuid() != 0:
            rc = cli.main(
                [
                    "issue",
                    "--api-base",
                    BASE,
                    "--token-file",
                    str(token_file),
                    "--out",
                    str(ro_dir / "codes.csv"),
                ]
            )
            captured = capsys.readouterr()
            assert rc == 2, captured.err
            assert requests == [] and responses == []
            assert not (ro_dir / "codes.csv").exists()
            assert "不可写" in captured.err or "无法写入" in captured.err
    finally:
        os.chmod(ro_dir, 0o755)


def test_cli_issue_output_is_directory_does_not_call_api(
    token_file, tmp_path, fake_api, capsys
):
    requests, responses = fake_api
    target = tmp_path / "target_dir"
    target.mkdir()
    rc = cli.main(
        [
            "issue",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--out",
            str(target),
            "--force",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 2 and requests == [] and responses == []
    assert "目录" in captured.err


def test_cli_issue_disk_probe_failure_does_not_call_api(
    token_file, tmp_path, fake_api, capsys, monkeypatch
):
    requests, responses = fake_api
    out = tmp_path / "disk-full.csv"

    def fail_probe(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli, "_probe_disk_space", fail_probe)
    rc = cli.main(
        [
            "issue",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 2 and requests == [] and responses == []
    assert not out.exists()
    assert not list(tmp_path.glob(".*.tmp"))
    assert not list(tmp_path.glob(".*.lock"))


@pytest.mark.parametrize("force", [False, True])
def test_cli_issue_concurrent_same_output_path_second_fails_before_api(
    token_file, tmp_path, fake_api, capsys, force
):
    requests, responses = fake_api
    out = tmp_path / "same.csv"
    first = cli._OutputReservation(str(out), force=force).prepare()
    try:
        argv = [
            "issue",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--out",
            str(out),
        ]
        if force:
            argv.append("--force")
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 2, captured.err
        assert requests == [] and responses == []
        if force:
            assert "另一个进程" in captured.err
        else:
            assert "已存在" in captured.err
    finally:
        first.cleanup()
    assert not out.exists()
    assert not list(tmp_path.glob(".*.lock"))
    assert not list(tmp_path.glob(".*.tmp"))


def test_cli_issue_api_failure_cleans_reserved_output(
    token_file, tmp_path, fake_api, capsys
):
    requests, responses = fake_api
    out = tmp_path / "failed.csv"
    responses.append(
        urllib.error.HTTPError(
            f"{BASE}/api/v1/admin/redeem-codes",
            500,
            "error",
            hdrs={},
            fp=io.BytesIO(b'{"detail":"internal"}'),
        )
    )
    rc = cli.main(
        [
            "issue",
            "--api-base",
            BASE,
            "--token-file",
            str(token_file),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 3, captured.err
    assert len(requests) == 1
    assert not out.exists()
    assert not list(tmp_path.glob(".*.lock"))
    assert not list(tmp_path.glob(".*.tmp"))
