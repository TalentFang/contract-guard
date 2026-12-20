"""P0 验收用例草案（测试员起草，待整改分支落地后执行）。

对应 /tmp/contract-audit-report.md 与产品经理 2026-10-19 整改方案中的 7 项 P0：
1. 兑换码 / 配对码熵（验收口径：>= 128 bit；注意架构师示例 token_hex(8) 仅 64 bit）
2. 兑换 429 限流
3. 模拟支付与 MOCK 兑换码在生产模式不可用
4. 生产模式启动自检拒止弱配置；.env.example / compose 无弱默认并透传配置
5. 上传文件魔数校验
6. /api/v1/events 限流
7. 匿名 job_id 访问控制（只读 token 或单 IP 限制）

运行：cd backend && python -m pytest tests/test_p0_acceptance.py -q
基线（整改前）预期多数用例为红，用于确认缺口可被测试捕获。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import math
import re
from pathlib import Path

import pytest


# ── 通用工具 ───────────────────────────────────────────────────────────

UNIQUE_IP = "203.0.113.10"


def _payload() -> dict:
    return {
        "blocks": [
            {
                "page_no": 1,
                "text": "第一条 租赁期限：自2026年1月1日起至2026年12月31日止。\n"
                "第二条 押金：乙方支付押金人民币5000元，租赁期满后押金不予退还。",
            }
        ],
        "filename": "租赁合同.txt",
    }


def _create_job(client, headers=None, ip: str | None = None) -> dict:
    h = dict(headers or {})
    if ip:
        h["X-Forwarded-For"] = ip
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(_payload(), ensure_ascii=False)},
        headers=h,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _use_proxy_ip(settings_env) -> None:
    """让 TestClient 的 peer 'testclient' 被视作可信代理，从而用 XFF 隔离限流桶。"""
    settings_env.trusted_proxies = "testclient,127.0.0.1,::1"


def _code_alphabet(body: str) -> int:
    if re.fullmatch(r"[0-9a-fA-F]+", body):
        return 16
    if re.fullmatch(r"[0-9A-Za-z]+", body):
        return 62
    if re.fullmatch(r"[0-9A-Za-z_-]+", body):
        return 64
    return 94


def _entropy_bits(code: str) -> float:
    body = re.sub(r"^[A-Za-z]{2,8}-", "", code)
    return len(body) * math.log2(_code_alphabet(body))


# ── 1. 兑换码 / 配对码熵 ───────────────────────────────────────────────


def test_pairing_code_entropy(client, settings_env):
    """配对码 >= 128bit 且可存入 PairingCode.code String(32)。"""
    _use_proxy_ip(settings_env)
    settings_env.anonymous_jobs_per_hour = 1000
    codes = []
    for i in range(40):
        resp = client.post(
            "/api/v1/auth/pair-code",
            headers={"X-Forwarded-For": f"198.51.100.{i % 250}"},
        )
        assert resp.status_code == 200, resp.text
        code = resp.json()["code"]
        assert _entropy_bits(code) >= 128, f"pairing code entropy too low: {code!r}"
        assert len(code) <= 32, f"pairing code does not fit String(32): {code!r}"
        codes.append(code)
    assert len(set(codes)) == len(codes), "pairing codes are not unique"


def test_redeem_code_entropy(client, settings_env):
    """兑换码 >= 128bit、CG- 前缀、总长 <= 32（String(32)）。"""
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 100},
        headers={"X-Admin-Token": "test-admin"},
    )
    assert resp.status_code == 200, resp.text
    codes = resp.json()["codes"]
    assert len(codes) == 100
    assert len(set(codes)) == 100, "redeem codes are not unique"
    for code in codes:
        assert code.startswith("CG-"), code
        assert len(code) <= 32, f"redeem code does not fit String(32): {code!r}"
        assert _entropy_bits(code) >= 128, f"redeem code entropy too low: {code!r}"


# ── 2. 兑换 429 限流 ───────────────────────────────────────────────────


def test_redeem_wrong_code_rate_limited_per_ip(client, settings_env):
    """契约：每 IP 每小时 10 次兑换尝试，第 11 次起 429（按 IP + 任务维度计数）。"""
    _use_proxy_ip(settings_env)
    ip = UNIQUE_IP
    job_id = _create_job(client, ip=ip)["job_id"]

    statuses = []
    for i in range(11):
        resp = client.post(
            f"/api/v1/jobs/{job_id}/redeem",
            json={"code": f"WRONG-CODE-{i:04d}"},
            headers={"X-Forwarded-For": ip},
        )
        statuses.append(resp.status_code)
    assert all(400 <= s < 500 for s in statuses[:10]), statuses
    assert all(s != 429 for s in statuses[:10]), statuses
    assert len(set(statuses[:10])) == 1, f"error status should be uniform: {statuses}"
    assert statuses[10] == 429, f"11th attempt should be 429: {statuses}"

    # 同 IP 新任务仍被 IP 限流拦截
    other_job = _create_job(client, ip=ip)["job_id"]
    blocked = client.post(
        f"/api/v1/jobs/{other_job}/redeem",
        json={"code": "WRONG-CODE-X"},
        headers={"X-Forwarded-For": ip},
    )
    assert blocked.status_code == 429, blocked.text

    # 换 IP 不受影响（限流键含 IP，不是全局限流）
    other_ip = "203.0.113.11"
    job_other = _create_job(client, ip=other_ip)["job_id"]
    allowed = client.post(
        f"/api/v1/jobs/{job_other}/redeem",
        json={"code": "WRONG-CODE-Y"},
        headers={"X-Forwarded-For": other_ip},
    )
    assert allowed.status_code != 429, allowed.text

    # 确认错误尝试没有解锁任务
    job = client.get(
        f"/api/v1/jobs/{job_id}",
        headers={"X-Forwarded-For": ip},
    )
    if job.status_code == 403:
        # 匿名只读 token 契约下，无 token 403 属预期；直接查库确认无 Entitlement
        from app import db
        from app.models import Entitlement

        with db.get_session_factory()() as session:
            assert session.query(Entitlement).filter_by(job_id=job_id).count() == 0
    else:
        assert job.status_code == 200, job.text
        if job.json().get("report"):
            assert job.json()["report"]["unlocked"] is False


def test_redeem_errors_are_uniform(client, settings_env):
    """不存在 / 已使用 / 已过期应返回一致的状态码与文案，避免枚举。"""
    from app import db
    from app.models import RedeemCode

    resp = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 1},
        headers={"X-Admin-Token": "test-admin"},
    )
    valid_code = resp.json()["codes"][0]

    job_a = _create_job(client)["job_id"]
    job_b = _create_job(client)["job_id"]
    ok = client.post(f"/api/v1/jobs/{job_a}/redeem", json={"code": valid_code})
    assert ok.status_code == 200, ok.text

    used = client.post(f"/api/v1/jobs/{job_b}/redeem", json={"code": valid_code})
    missing = client.post(
        f"/api/v1/jobs/{job_b}/redeem", json={"code": "CG-NOTEXIST0000"}
    )

    with db.get_session_factory()() as session:
        session.add(
            RedeemCode(
                code="CG-EXPIRED000",
                expires_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                - dt.timedelta(days=1),
            )
        )
        session.commit()
    expired = client.post(f"/api/v1/jobs/{job_b}/redeem", json={"code": "CG-EXPIRED000"})

    for r in (used, missing, expired):
        assert 400 <= r.status_code < 500, r.text
    assert used.status_code == missing.status_code == expired.status_code
    assert used.json() == missing.json() == expired.json()


# ── 3. 模拟支付 / MOCK 码在关闭后不可用 ────────────────────────────────


def test_mock_payment_and_mock_codes_disabled_when_flag_off(client, settings_env):
    settings_env.allow_mock_payment = False
    job_id = _create_job(client)["job_id"]

    r1 = client.post(f"/api/v1/jobs/{job_id}/mock-pay")
    assert r1.status_code == 403, r1.text

    for code in ("MOCK-PAY", "MOCK-UNLOCK", "CG-MOCK"):
        r = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": code})
        assert r.status_code in (400, 403, 404), f"{code}: {r.status_code} {r.text}"

    job = client.get(f"/api/v1/jobs/{job_id}").json()
    if job.get("report"):
        assert job["report"]["unlocked"] is False


# ── 4. 生产模式启动自检 + 部署配置静态检查 ─────────────────────────────

PROD_BASE_ENV = {
    "ENV": "production",
    "APP_ENV": "production",
    "ENVIRONMENT": "production",
    "ADMIN_TOKEN": "a" * 64,
    "ALLOW_MOCK_PAYMENT": "false",
    "DEV_AUTH_ENABLED": "false",
    "CORS_ORIGINS": "https://app.contract-guard.example.com",
    "TRUSTED_PROXIES": "127.0.0.1,::1",
    "OCR_ENABLED": "false",
    "CLEANUP_INTERVAL_SECONDS": "0",
    "WORKER_INLINE": "false",
    "ANONYMOUS_JOBS_PER_HOUR": "5",
    "JOBS_PER_USER_PER_DAY": "30",
}


@pytest.fixture()
def _fresh_settings_cache():
    from app.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _start_prod_app(monkeypatch, tmp_path, overrides=None):
    from fastapi.testclient import TestClient
    from app.config import get_settings

    env = {
        **PROD_BASE_ENV,
        "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'prod.db'}",
        "UPLOAD_DIR": str(tmp_path / "prod_uploads"),
        **(overrides or {}),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()

    from app.main import create_app

    test_client = TestClient(create_app())
    test_client.__enter__()
    return test_client


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"ADMIN_TOKEN": ""}, id="empty-admin-token"),
        pytest.param({"ADMIN_TOKEN": "short-token-123"}, id="short-admin-token"),
        pytest.param({"ALLOW_MOCK_PAYMENT": "true"}, id="mock-payment-on"),
        pytest.param({"DEV_AUTH_ENABLED": "true"}, id="dev-auth-on"),
        pytest.param({"CORS_ORIGINS": "*"}, id="cors-wildcard"),
        pytest.param({"CORS_ORIGINS": "http://localhost:5173"}, id="cors-localhost"),
        pytest.param(
            {"CORS_ORIGINS": "https://app.example.com,http://127.0.0.1:5173"},
            id="cors-loopback",
        ),
    ],
)
def test_production_startup_refuses_weak_config(
    monkeypatch, tmp_path, _fresh_settings_cache, overrides
):
    with pytest.raises((RuntimeError, ValueError, SystemExit)):
        tc = _start_prod_app(monkeypatch, tmp_path, overrides)
        try:
            resp = tc.get("/api/v1/health")
            assert resp.status_code != 200
        finally:
            tc.__exit__(None, None, None)


def test_production_startup_accepts_hardened_config(
    monkeypatch, tmp_path, _fresh_settings_cache
):
    tc = _start_prod_app(monkeypatch, tmp_path)
    try:
        resp = tc.get("/api/v1/health")
        assert resp.status_code == 200, resp.text

        # 生产模式下即使跑起来，模拟支付与 MOCK 码也必须不可用
        created = _create_job(tc)
        job_id = created["job_id"]
        headers = {}
        if created.get("access_token"):
            headers["X-Job-Token"] = created["access_token"]
        r = tc.post(f"/api/v1/jobs/{job_id}/mock-pay", headers=headers)
        assert r.status_code in (403, 404), r.text
        r = tc.post(
            f"/api/v1/jobs/{job_id}/redeem",
            json={"code": "MOCK-PAY"},
            headers=headers,
        )
        assert r.status_code in (400, 403, 404), r.text
    finally:
        tc.__exit__(None, None, None)


def _repo_file(name: str) -> str:
    path = Path(__file__).resolve().parents[1] / name
    assert path.exists(), f"missing {name}"
    return path.read_text(encoding="utf-8")


def test_env_example_has_no_weak_defaults():
    text = _repo_file(".env.example")
    kv = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        kv[key.strip()] = value.strip()

    assert "contract-change-me" not in text
    assert kv.get("ADMIN_TOKEN", "") in ("", "__CHANGE_ME__", "<CHANGE_ME>"), kv
    pg = kv.get("POSTGRES_PASSWORD", "")
    assert pg not in ("contract-change-me", "postgres", "password"), pg
    assert pg == "" or pg.startswith(("__", "<")), pg
    assert "LLM_SESSION_ID" in kv, "LLM_SESSION_ID must be documented"


def test_compose_has_no_weak_password_default_and_passes_config():
    text = _repo_file("docker-compose.yml")
    assert "contract-change-me" not in text
    # POSTGRES_PASSWORD 必须来自必填变量或 env_file，不得有回退默认值
    assert "env_file" in text or ":?" in text, (
        "compose should require POSTGRES_PASSWORD (:?) or use env_file"
    )
    if "env_file" not in text:
        for key in (
            "LLM_SESSION_ID",
            "LLM_TIMEOUT_SECONDS",
            "OCR_ENABLED",
            "PAIRING_CODE_TTL_SECONDS",
        ):
            assert key in text, f"{key} not passed through docker-compose.yml"


# ── 5. 上传魔数校验 ────────────────────────────────────────────────────


def _post_upload(client, filename: str, content: bytes):
    return client.post(
        "/api/v1/jobs",
        files=[("file", (filename, content, "application/octet-stream"))],
    )


def test_upload_rejects_spoofed_pdf_magic(client, settings_env):
    settings_env.worker_inline = False
    before = list(Path(settings_env.upload_dir).rglob("*"))
    for name, content in [
        ("fake.pdf", b"PK\x03\x04" + b"\x00" * 64),
        ("plain.pdf", b"just some text pretending to be pdf"),
    ]:
        resp = _post_upload(client, name, content)
        assert resp.status_code == 400, f"{name}: {resp.status_code} {resp.text}"
    after = list(Path(settings_env.upload_dir).rglob("*"))
    assert after == before, "rejected uploads must not leave files behind"


def test_upload_rejects_spoofed_image_magic(client, settings_env):
    settings_env.worker_inline = False
    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    jpeg_header = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    cases = [
        ("fake.png", b"%PDF-1.4\n" + b"0" * 64),  # PNG 位置放 PDF
        ("fake.jpg", png_header),  # JPG 位置放 PNG
        ("text.jpeg", b"not an image at all"),
        ("fake.webp", jpeg_header),  # WEBP 位置放 JPEG
    ]
    for name, content in cases:
        resp = _post_upload(client, name, content)
        assert resp.status_code == 400, f"{name}: {resp.status_code} {resp.text}"


def test_upload_accepts_valid_magic_for_png_and_pdf(client, settings_env, tmp_path):
    from PIL import Image
    import fitz

    settings_env.worker_inline = False

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (255, 255, 255)).save(buf, format="PNG")
    resp = _post_upload(client, "ok.png", buf.getvalue())
    assert resp.status_code == 202, resp.text

    pdf_path = tmp_path / "ok.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Contract", fontsize=12)
    doc.save(str(pdf_path))
    doc.close()
    resp = _post_upload(client, "ok.pdf", pdf_path.read_bytes())
    assert resp.status_code == 202, resp.text


# ── 6. /api/v1/events 限流 ─────────────────────────────────────────────


def test_events_rate_limited(client, settings_env):
    """契约：每 IP 每分钟 60 次，第 61 次起 429。"""
    _use_proxy_ip(settings_env)
    ip = "203.0.113.20"
    statuses = []
    for i in range(61):
        resp = client.post(
            "/api/v1/events",
            json={"name": "page_view", "job_id": "x" * 32, "props": {"i": str(i)}},
            headers={"X-Forwarded-For": ip},
        )
        statuses.append(resp.status_code)
    assert statuses[:60] == [202] * 60, f"first 60 events should pass: {statuses}"
    assert statuses[60] == 429, f"61st event should be 429: {statuses}"

    # 限流按 IP：另一 IP 仍可上报
    other = client.post(
        "/api/v1/events",
        json={"name": "page_view", "props": {}},
        headers={"X-Forwarded-For": "203.0.113.21"},
    )
    assert other.status_code == 202, other.text


# ── 7. 匿名 job_id 访问控制 ────────────────────────────────────────────


def test_anonymous_job_id_high_entropy(client, settings_env):
    settings_env.worker_inline = False
    job_ids = []
    for i in range(20):
        job_ids.append(_create_job(client, ip=f"198.51.100.{10 + i}")["job_id"])
    assert len(set(job_ids)) == 20
    for job_id in job_ids:
        # 32 位十六进制 uuid4: 名义 128 bit、实际 122 bit；至少 >= 96 bit
        assert _entropy_bits(job_id) >= 96, job_id


def test_anonymous_job_read_access_control(client, settings_env):
    """契约：创建响应返回 access_token；查询/导出/兑换需带 X-Job-Token，缺失或错误 403。"""
    _use_proxy_ip(settings_env)
    ip = "203.0.113.30"
    created = _create_job(client, ip=ip)
    job_id = created["job_id"]

    assert "access_token" in created, f"missing access_token: {created}"
    token = created["access_token"]
    assert isinstance(token, str) and token, token
    assert _entropy_bits(token) >= 96, f"read token entropy too low: {token!r}"

    base = {"X-Forwarded-For": ip}
    with_token = {**base, "X-Job-Token": token}
    wrong = {**base, "X-Job-Token": "wrong-token-value"}

    # GET job
    assert client.get(f"/api/v1/jobs/{job_id}", headers=base).status_code == 403
    assert client.get(f"/api/v1/jobs/{job_id}", headers=wrong).status_code == 403
    ok = client.get(f"/api/v1/jobs/{job_id}", headers=with_token)
    assert ok.status_code == 200, ok.text
    assert ok.json()["job_id"] == job_id

    # 导出报告（匿名任务默认同步处理完成，worker_inline=True）
    assert client.get(f"/api/v1/jobs/{job_id}/export", headers=base).status_code == 403
    exp = client.get(f"/api/v1/jobs/{job_id}/export", headers=with_token)
    assert exp.status_code == 200, exp.text

    # 兑换：无 token 403；带 token 进入正常兑换逻辑（非 403）
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem",
            json={"code": "WRONG-CODE-0000"},
            headers=base,
        ).status_code
        == 403
    )
    with_tok = client.post(
        f"/api/v1/jobs/{job_id}/redeem",
        json={"code": "WRONG-CODE-0000"},
        headers=with_token,
    )
    assert with_tok.status_code != 403, with_tok.text
