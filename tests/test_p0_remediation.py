"""P0 整改回归测试：生产自检、兑换码/配对码熵、限流与统一错误、上传校验、埋点脱敏、过期清理。"""

from __future__ import annotations

import datetime as dt
import io
import re
from pathlib import Path

import pytest


def _create_text_job(client, payload) -> dict:
    import json

    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _png_bytes(width: int = 20, height: int = 20) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _pdf_bytes(tmp_path: Path, name: str = "a.pdf") -> bytes:
    import fitz

    path = tmp_path / name
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "合同 test content 押金不予退还", fontname="china-s", fontsize=12)
    doc.save(str(path))
    doc.close()
    return path.read_bytes()


# ── P0-3 生产启动自检 ──────────────────────────────────────────────────


def _prod_settings(**overrides):
    from app.config import Settings

    base = dict(
        _env_file=None,
        app_env="production",
        admin_token="a" * 40,
        allow_mock_payment=False,
        dev_auth_enabled=False,
        postgres_password="a-strong-unique-password-9f3k",
        cors_origins="https://contract-guard.example.com",
        database_url="postgresql+psycopg://contract:secret@db:5432/contract_guard",
    )
    base.update(overrides)
    return Settings(**base)


def test_production_validation_passes_with_safe_config():
    from app.config import validate_runtime_settings

    validate_runtime_settings(_prod_settings())
    # development 零配置不受影响
    from app.config import Settings

    validate_runtime_settings(Settings(_env_file=None))


@pytest.mark.parametrize(
    "overrides,needle",
    [
        ({"admin_token": ""}, "ADMIN_TOKEN"),
        ({"admin_token": "shortsecret-value"}, "ADMIN_TOKEN"),
        ({"allow_mock_payment": True}, "ALLOW_MOCK_PAYMENT"),
        ({"dev_auth_enabled": True}, "DEV_AUTH_ENABLED"),
        ({"postgres_password": ""}, "POSTGRES_PASSWORD"),
        ({"postgres_password": "contract-change-me"}, "POSTGRES_PASSWORD"),
        ({"cors_origins": "*"}, "CORS_ORIGINS"),
        ({"cors_origins": "https://example.com,http://localhost:5173"}, "CORS_ORIGINS"),
        ({"cors_origins": "http://contract-guard.example.com"}, "CORS_ORIGINS"),
        ({"database_url": "sqlite+pysqlite:///./data/contract_guard.db"}, "DATABASE_URL"),
    ],
)
def test_production_validation_rejects_unsafe_config(overrides, needle):
    from app.config import validate_runtime_settings

    with pytest.raises(RuntimeError) as exc:
        validate_runtime_settings(_prod_settings(**overrides))
    msg = str(exc.value)
    assert "APP_ENV=production 启动自检失败" in msg
    assert needle in msg
    # 错误信息不得回显任何密钥/口令值
    assert "shortsecret-value" not in msg
    assert "contract-change-me" not in msg


def test_production_validation_rejects_unknown_app_env():
    from app.config import validate_runtime_settings

    with pytest.raises(RuntimeError) as exc:
        validate_runtime_settings(_prod_settings(app_env="staging"))
    assert "APP_ENV" in str(exc.value)


def test_create_app_refuses_invalid_production_env(monkeypatch):
    from app.config import get_settings
    from app.main import create_app

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ADMIN_TOKEN", "shortsecret-value")
    monkeypatch.setenv("POSTGRES_PASSWORD", "contract-change-me")
    monkeypatch.setenv("ALLOW_MOCK_PAYMENT", "true")
    monkeypatch.setenv("DEV_AUTH_ENABLED", "true")
    monkeypatch.setenv("CORS_ORIGINS", "*")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError) as exc:
            create_app()
    finally:
        get_settings.cache_clear()
    msg = str(exc.value)
    for needle in (
        "ADMIN_TOKEN",
        "ALLOW_MOCK_PAYMENT",
        "DEV_AUTH_ENABLED",
        "POSTGRES_PASSWORD",
        "CORS_ORIGINS",
    ):
        assert needle in msg
    assert "shortsecret-value" not in msg
    assert "contract-change-me" not in msg


# ── P0-4 兑换码/配对码熵、统一文案与限流 ────────────────────────────────


def test_redeem_and_pair_codes_are_128bit(client):
    import secrets as real_secrets

    resp = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 2},
        headers={"X-Admin-Token": "test-admin"},
    )
    assert resp.status_code == 200
    codes = resp.json()["codes"]
    assert len(set(codes)) == 2
    for code in codes:
        assert re.fullmatch(r"CG-[0-9A-F]{32}", code), code

    pair_codes = [client.post("/api/v1/auth/pair-code").json()["code"] for _ in range(2)]
    assert len(set(pair_codes)) == 2
    for code in pair_codes:
        assert re.fullmatch(r"[0-9A-F]{32}", code), code
    assert real_secrets.token_hex(16).upper().isupper()


def test_old_short_code_rejected_with_unified_400(client, rental_payload):
    job_id = _create_text_job(client, rental_payload)["job_id"]
    resp = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": "CG-AAAAAAAA"}
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "兑换码无效或已使用"


def test_code_columns_and_migration_helper():
    from app import db
    from app.models import Entitlement, PairingCode, RedeemCode

    assert RedeemCode.__table__.c.code.type.length == 64
    assert PairingCode.__table__.c.code.type.length == 64
    assert Entitlement.__table__.c.code.type.length == 64
    assert db._column_length({"type": "VARCHAR(16)"}) == 16
    assert db._column_length({"type": "VARCHAR(64)"}) == 64
    assert db._column_length({"type": "TEXT"}) is None


def test_redeem_errors_unified_for_missing_used_expired(client, rental_payload):
    from app import db
    from app.models import RedeemCode, utcnow

    job_id = _create_text_job(client, rental_payload)["job_id"]
    other_job_id = _create_text_job(client, rental_payload)["job_id"]
    now = utcnow()
    with db.get_session_factory()() as session:
        session.add_all(
            [
                RedeemCode(code="CG-" + "1" * 32, used_at=now, used_by_job_id=other_job_id),
                RedeemCode(
                    code="CG-" + "2" * 32,
                    expires_at=now - dt.timedelta(seconds=10),
                ),
            ]
        )
        session.commit()

    details = set()
    for code in ("CG-" + "0" * 32, "CG-" + "1" * 32, "CG-" + "2" * 32):
        resp = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": code})
        assert resp.status_code == 400
        details.add(resp.json()["detail"])
    assert details == {"兑换码无效或已使用"}


def test_redeem_failure_limit_per_ip(client, rental_payload):
    job_id = _create_text_job(client, rental_payload)["job_id"]
    for i in range(10):
        resp = client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": f"NOPE-{i:04d}"}
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "兑换码无效或已使用"
    blocked = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": f"NOPE-9999"}
    )
    assert blocked.status_code == 429


def test_redeem_attempt_limit_per_ip(client, rental_payload):
    job_id = _create_text_job(client, rental_payload)["job_id"]
    # 首个 MOCK 码解锁后，同任务重复兑换幂等成功（不占失败额度，但计入 30/h 尝试上限）
    for _ in range(30):
        resp = client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-PAY"}
        )
        assert resp.status_code == 200, resp.text
    blocked = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-PAY"})
    assert blocked.status_code == 429


def test_pair_code_and_pair_rate_limits(client):
    from app.main import _reset_rate_limiter

    # pair-code 与 /auth/pair 合并 20/h/IP 同一桶：先 20 次生成成功，第 21 次 429
    for _ in range(20):
        resp = client.post("/api/v1/auth/pair-code")
        assert resp.status_code == 200, resp.text
    assert client.post("/api/v1/auth/pair-code").status_code == 429
    # 同一 IP 的 pair 请求共享该桶，也已耗尽
    assert client.post("/api/v1/auth/pair", json={"code": "NOT-A-CODE"}).status_code == 429

    _reset_rate_limiter()
    # 仅 pair 20 次（无效码）返回统一 400，第 21 次 429
    for _ in range(20):
        resp = client.post("/api/v1/auth/pair", json={"code": "NOT-A-CODE"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "配对码无效或已使用"
    assert client.post("/api/v1/auth/pair", json={"code": "NOT-A-CODE"}).status_code == 429


def test_rate_limit_trusted_proxy_and_spoofed_xff(client, settings_env, monkeypatch):
    from app import main as main_mod

    # 未受信代理时伪造 XFF 无效：不同 XFF 仍落在同一 IP 桶
    monkeypatch.setitem(main_mod._RATE_LIMITS, "pair", (2, 3600.0))
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.1"}
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.2"}
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.3"}
    ).status_code == 429

    # 受信代理（testclient）时按真实客户端 IP 分桶：不同真实 IP 互不影响
    from app.main import _reset_rate_limiter

    _reset_rate_limiter()
    settings_env.trusted_proxies = "testclient"
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.1"}
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.1"}
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.1"}
    ).status_code == 429
    assert client.post(
        "/api/v1/auth/pair-code", headers={"X-Forwarded-For": "203.0.113.2"}
    ).status_code == 200


def test_events_job_read_export_delete_rate_limits(
    client, settings_env, rental_payload, monkeypatch
):
    from app import main as main_mod

    job_id = _create_text_job(client, rental_payload)["job_id"]

    monkeypatch.setitem(main_mod._RATE_LIMITS, "events", (3, 60.0))
    for _ in range(3):
        assert client.post("/api/v1/events", json={"name": "e"}).status_code == 202
    assert client.post("/api/v1/events", json={"name": "e"}).status_code == 429

    monkeypatch.setitem(main_mod._RATE_LIMITS, "job_read", (3, 60.0))
    for _ in range(3):
        assert client.get(f"/api/v1/jobs/{job_id}").status_code == 200
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 429

    # export 与 delete 合计共用同一桶：先 export 两次成功，再 delete 一次消耗最后额度
    monkeypatch.setitem(main_mod._RATE_LIMITS, "export_delete", (3, 3600.0))
    for _ in range(2):
        assert client.get(f"/api/v1/jobs/{job_id}/export").status_code == 200
    # 删除不存在的任务也会消耗额度（404）
    assert client.delete("/api/v1/jobs/not-exist").status_code == 404
    assert client.get(f"/api/v1/jobs/{job_id}/export").status_code == 429
    assert client.delete("/api/v1/jobs/not-exist").status_code == 429


# ── P0-5 匿名任务访问、埋点脱敏与到期清理 ─────────────────────────────


def test_anonymous_job_capability_entropy_and_headers(client, rental_payload):
    first = _create_text_job(client, rental_payload)["job_id"]
    second = _create_text_job(client, rental_payload)["job_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", first)
    assert first != second

    resp = client.get(f"/api/v1/jobs/{first}")
    assert resp.status_code == 200
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"


def test_event_does_not_store_job_id(client, settings_env, rental_payload):
    from app import db
    from app.models import Event

    job_id = _create_text_job(client, rental_payload)["job_id"]
    resp = client.post(
        "/api/v1/events",
        json={"name": "unlock_click", "job_id": job_id, "props": {"ok": True}},
    )
    assert resp.status_code == 202
    with db.get_session_factory()() as session:
        row = session.query(Event).order_by(Event.id.desc()).first()
        assert row is not None
        # M2：原始 job_id 永不落库；匿名任务允许关联到随机 track_id（job_ref）
        assert row.job_id is None
        assert row.user_id is None
        assert row.props == {}  # 未列入白名单的 props 键被丢弃
        assert row.job_ref is not None and row.job_ref != job_id
    # M2：不存在的 job_id 不再 400（避免枚举），降级为匿名事件且无关联
    bad = client.post("/api/v1/events", json={"name": "unlock_click", "job_id": "0" * 32})
    assert bad.status_code == 202
    with db.get_session_factory()() as session:
        latest = session.query(Event).order_by(Event.id.desc()).first()
        assert latest.job_ref is None
        assert latest.job_id is None


# ── P1-1 上传 magic bytes + 图片像素上限 ────────────────────────────────


def test_upload_rejects_fake_pdf_and_mismatched_image(client):
    fake_pdf = client.post(
        "/api/v1/jobs",
        files={"file": ("fake.pdf", b"not a real pdf at all", "application/pdf")},
    )
    assert fake_pdf.status_code == 400
    assert "文件内容与扩展名不一致或已损坏" in fake_pdf.json()["detail"]

    png_bytes = _png_bytes()
    renamed = client.post(
        "/api/v1/jobs",
        files={"file": ("fake.jpg", png_bytes, "image/jpeg")},
    )
    assert renamed.status_code == 400
    assert "文件内容与扩展名不一致或已损坏" in renamed.json()["detail"]

    garbage_png = client.post(
        "/api/v1/jobs",
        files={"file": ("fake.png", b"\x89PNG\r\n\x1a\n" + b"garbage", "image/png")},
    )
    assert garbage_png.status_code == 400
    assert "文件内容与扩展名不一致或已损坏" in garbage_png.json()["detail"]


def test_upload_rejects_over_pixel_limit(client, settings_env, monkeypatch):
    monkeypatch.setattr(settings_env, "max_image_pixels", 100)
    big = client.post(
        "/api/v1/jobs",
        files={"file": ("big.png", _png_bytes(20, 20), "image/png")},
    )
    assert big.status_code == 400
    assert "图片像素超过上限" in big.json()["detail"]

    small = client.post(
        "/api/v1/jobs",
        files={"file": ("small.png", _png_bytes(10, 10), "image/png")},
    )
    assert small.status_code == 202, small.text


def test_upload_accepts_valid_pdf(client, tmp_path):
    data = _pdf_bytes(tmp_path)
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("contract.pdf", data, "application/pdf")},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["status"] == "done", job


# ── P0-5 到期清理可靠性（含上传文件）───────────────────────────────────


def test_expired_file_job_cleanup_removes_files(client, settings_env, tmp_path):
    from app import db
    from app.models import Job, utcnow
    from app.services.pipeline import cleanup_expired

    data = _pdf_bytes(tmp_path, "b.pdf")
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("contract.pdf", data, "application/pdf")},
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    assert client.get(f"/api/v1/jobs/{job_id}").json()["status"] == "done"

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        import json as _json

        paths = [Path(p) for p in _json.loads(job.file_path)]
        assert paths and all(p.exists() for p in paths)
        job.expires_at = utcnow() - dt.timedelta(seconds=5)
        session.commit()

    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 404
    assert cleanup_expired(settings_env) == 1
    with db.get_session_factory()() as session:
        assert session.get(Job, job_id) is None
    assert all(not p.exists() for p in paths)
    assert cleanup_expired(settings_env) == 0


# ── P0-4 请求模型长度与 .env.example 基线 ─────────────────────────────


def test_schemas_accept_35_char_codes_and_reject_over_64(client, rental_payload):
    from pydantic import ValidationError

    from app.schemas import PairRequest, RedeemRequest

    # CG- + 32 hex = 35 字符，必须通过请求模型校验（不得 422）
    long_code = "CG-" + "A" * 32
    assert len(long_code) == 35
    assert RedeemRequest(code=long_code).code == long_code
    pair_code = "A" * 32
    assert PairRequest(code=pair_code).code == pair_code
    for model in (PairRequest, RedeemRequest):
        with pytest.raises(ValidationError):
            model(code="A" * 65)

    job_id = _create_text_job(client, rental_payload)["job_id"]
    resp = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": long_code})
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "兑换码无效或已使用"
    resp = client.post("/api/v1/auth/pair", json={"code": pair_code})
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "配对码无效或已使用"


def test_env_example_has_no_weak_defaults_and_lists_production_keys():
    env_example = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    lines = [line.strip() for line in env_example.splitlines()]
    assert "POSTGRES_PASSWORD=contract-change-me" not in env_example
    assert "POSTGRES_PASSWORD=" in lines
    assert "LLM_SESSION_ID=" in lines
    assert "APP_ENV=development" in lines
    assert "MAX_IMAGE_PIXELS=50000000" in lines
    assert "contractguard.example.com" in env_example


# ── 架构师补充项：旧短码迁移、生产仅 warn、日志脱敏、限流配置 ──────────


def test_legacy_short_codes_invalidated_and_long_codes_preserved(tmp_path):
    import datetime as dt

    from app import db
    from app.models import PairingCode, RedeemCode, User

    db.configure(f"sqlite+pysqlite:///{tmp_path / 'legacy.db'}")
    try:
        db.init_db()
        now = dt.datetime.now(dt.UTC)
        old_redeem = RedeemCode(
            code="CG-AAAAAAAA", expires_at=now + dt.timedelta(days=1)
        )
        new_redeem = RedeemCode(
            code="CG-" + "B" * 32, expires_at=now + dt.timedelta(days=1)
        )
        with db.get_session_factory()() as session:
            user = User()
            session.add(user)
            session.flush()
            session.add_all([
                old_redeem,
                new_redeem,
                PairingCode(
                    code="AAAAAAAA", user_id=user.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                PairingCode(
                    code="C" * 32, user_id=user.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
            ])
            session.commit()

        # 幂等执行两次
        db._run_light_migrations(db.get_engine())
        db._run_light_migrations(db.get_engine())
        with db.get_session_factory()() as session:
            old_row = session.get(RedeemCode, "CG-AAAAAAAA")
            new_row = session.get(RedeemCode, "CG-" + "B" * 32)
            def _aware(value):
                return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value

            assert old_row is not None and _aware(old_row.expires_at) < now
            assert new_row is not None and _aware(new_row.expires_at) > now
            assert session.get(PairingCode, "AAAAAAAA") is None
            assert session.get(PairingCode, "C" * 32) is not None
    finally:
        db.configure("sqlite+pysqlite:///:memory:")


def test_production_warn_only_items_do_not_block_startup(caplog):
    import logging

    from app.config import _production_warnings, validate_runtime_settings

    s = _prod_settings(
        trusted_proxies="172.16.0.0/12,127.0.0.1,::1",
        wx_appid="",
        wx_secret="",
        llm_api_key="",
    )
    warnings = _production_warnings(s)
    assert any("TRUSTED_PROXIES" in w for w in warnings)
    assert any("WX_APPID" in w for w in warnings)
    assert any("LLM_API_KEY" in w for w in warnings)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        validate_runtime_settings(s)  # 不抛异常
    assert "启动告警" in caplog.text
    # 显式窄代理/密钥齐全时无对应告警
    ok = _prod_settings(
        trusted_proxies="203.0.113.10,127.0.0.1,::1",
        wx_appid="wx-id",
        wx_secret="wx-secret-value",
        llm_api_key="llm-key-value",
    )
    assert _production_warnings(ok) == []
    # 不泄露密钥值
    assert "wx-secret-value" not in caplog.text
    assert "llm-key-value" not in caplog.text


def test_worker_run_forever_validates_before_db_init(monkeypatch):
    from app import worker
    from app.config import Settings

    calls = []
    monkeypatch.setattr(worker, "validate_runtime_settings", lambda s: calls.append("validate"))
    monkeypatch.setattr(worker.db, "init_db", lambda: calls.append("init_db"))
    monkeypatch.setattr(Settings, "ensure_dirs", lambda self: calls.append("ensure_dirs"))
    monkeypatch.setattr(worker, "run_once", lambda s: False)
    s = Settings(_env_file=None)
    assert worker.run_forever(settings=s, max_iterations=0) == 0
    assert calls[:3] == ["validate", "ensure_dirs", "init_db"]
    assert s.app_env == "development"


def test_logs_do_not_contain_full_job_id_or_codes(client, rental_payload, caplog):
    import logging

    with caplog.at_level(logging.DEBUG):
        job_id = _create_text_job(client, rental_payload)["job_id"]
        resp = client.post(
            "/api/v1/admin/redeem-codes",
            json={"count": 1},
            headers={"X-Admin-Token": "test-admin"},
        )
        code = resp.json()["codes"][0]
        assert client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": code}).status_code == 200
        assert client.get(f"/api/v1/jobs/{job_id}/export").status_code == 200
    # 过滤 httpx 客户端自身打印的请求 URL（属测试客户端日志，不是应用日志）
    app_messages = "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("httpx")
    )
    assert job_id not in app_messages
    assert code not in app_messages


def test_rate_limit_thresholds_come_from_settings(monkeypatch):
    from app.config import Settings, get_settings
    from app.main import create_app
    from app import main as main_mod

    monkeypatch.setenv("RATE_LIMIT_PAIR_PER_HOUR", "7")
    monkeypatch.setenv("RATE_LIMIT_REDEEM_PER_HOUR", "9")
    monkeypatch.setenv("RATE_LIMIT_REDEEM_FAIL_PER_HOUR", "3")
    monkeypatch.setenv("RATE_LIMIT_JOB_READ_PER_MINUTE", "11")
    monkeypatch.setenv("RATE_LIMIT_EXPORT_DELETE_PER_HOUR", "13")
    monkeypatch.setenv("RATE_LIMIT_EVENTS_PER_MINUTE", "17")
    get_settings.cache_clear()
    try:
        create_app()
        limits = dict(main_mod._RATE_LIMITS)
    finally:
        get_settings.cache_clear()
    assert limits["pair"] == (7, 3600.0)
    assert limits["redeem"] == (9, 3600.0)
    assert limits["redeem_fail"] == (3, 3600.0)
    assert limits["job_read"] == (11, 60.0)
    assert limits["export_delete"] == (13, 3600.0)
    assert limits["events"] == (17, 60.0)


# ── M1 最终回归缺陷：worker 启动清理 / 失败清理上传 / PG 迁移事务 ─────────


def test_worker_startup_cleans_expired_jobs_and_files(monkeypatch, settings_env, tmp_path):
    from app import db, worker
    from app.models import Job, utcnow

    upload_dir = settings_env.upload_dir
    upload_dir.mkdir(parents=True, exist_ok=True)
    stale_file = upload_dir / "stale_upload.pdf"
    stale_file.write_bytes(b"%PDF-1.4 stale")

    with db.get_session_factory()() as session:
        job = Job(
            source="file",
            filename="stale.pdf",
            file_path=f'["{stale_file}"]',
            file_size=stale_file.stat().st_size,
            status="failed",
            expires_at=utcnow() - dt.timedelta(hours=1),
        )
        session.add(job)
        session.commit()
        job_id = job.id

    monkeypatch.setattr(settings_env, "cleanup_interval_seconds", 600)
    processed = []
    monkeypatch.setattr(worker, "run_once", lambda s: processed.append(s) or False)
    assert worker.run_forever(settings=settings_env, max_iterations=0) == 0
    with db.get_session_factory()() as session:
        assert session.get(Job, job_id) is None
    assert not stale_file.exists()
    assert processed == [settings_env]


def test_failed_parse_removes_uploaded_files(client, settings_env, tmp_path):
    import fitz

    # 21 页 PDF 超默认 20 页上限：后台解析失败后必须清理已落盘上传文件
    pdf_path = tmp_path / "too-many-pages.pdf"
    doc = fitz.open()
    for _ in range(21):
        page = doc.new_page()
        page.insert_text((72, 72), "合同 test page", fontname="china-s", fontsize=12)
    doc.save(str(pdf_path))
    doc.close()
    data = pdf_path.read_bytes()

    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("too-many-pages.pdf", data, "application/pdf")},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert "页数超过上限" in (job.get("error") or "")
    assert list(settings_env.upload_dir.glob(f"{job_id}_*")) == []
    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        row = session.get(Job, job_id)
        assert row is not None and row.payload is None


def test_postgres_code_column_migration_uses_fresh_inspect_after_failed_tx(monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    from app import db

    class FakeConn:
        def __init__(self):
            self.alter_attempted = False

        def execute(self, stmt):
            sql = str(stmt)
            if "ALTER TABLE" in sql and not self.alter_attempted:
                self.alter_attempted = True
                raise OperationalError(sql, {}, Exception("current transaction is aborted"))

    class FakeEngine:
        dialect = SimpleNamespace(name="postgresql")

        def __init__(self):
            self.conn = FakeConn()
            self.begin_calls = 0

        def begin(self):
            self.begin_calls += 1
            conn = self.conn

            class Tx:
                def __enter__(self):
                    return conn

                def __exit__(self, exc_type, exc, tb):
                    return False

            return Tx()

    class FakeInspector:
        def __init__(self, length):
            self.length = length

        def has_table(self, table):
            return table == "redeem_codes"

        def get_columns(self, table):
            return [{"name": "code", "type": f"VARCHAR({self.length})"}]

    engine = FakeEngine()
    column_checks = []

    class ConcurrentInspector(FakeInspector):
        def get_columns(self, table):
            # 第一次看到旧宽度，失败回滚后重新 inspect 看到并发迁移已扩宽
            column_checks.append(table)
            return super().get_columns(table) if False else [
                {"name": "code", "type": "VARCHAR(16)" if len(column_checks) == 1 else "VARCHAR(64)"}
            ]

    monkeypatch.setattr(db, "inspect", lambda target: ConcurrentInspector(16))
    db._run_light_migrations(engine)
    assert engine.conn.alter_attempted is True
    assert column_checks == ["redeem_codes", "redeem_codes"]
    # 第一次 begin 是失败的 ALTER 事务，后续是旧短码作废事务（相互独立）
    assert engine.begin_calls >= 2

    # 失败后重新确认为 16 时仍应抛出（不允许静默忽略迁移失败）
    engine2 = FakeEngine()
    monkeypatch.setattr(db, "inspect", lambda target: FakeInspector(16))
    with pytest.raises(OperationalError):
        db._run_light_migrations(engine2)
