"""安全加固与评审修复回归测试：鉴权、限流配额、文件上限、原子兑换、失败清理等。"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
from pathlib import Path

import pytest


def _create_text_job_created(client, payload, headers=None):
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
        headers=headers or {},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _create_text_job(client, payload, headers=None, expect=202):
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
        headers=headers or {},
    )
    assert resp.status_code == expect, resp.text
    return resp.json()["job_id"] if expect == 202 else resp


def _job_headers(created: dict) -> dict:
    return {"X-Job-Token": created["access_token"]}


def _login(client, code: str) -> dict:
    resp = client.post("/api/v1/auth/wx-login", json={"code": code})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _make_pdf_bytes(tmp_path: Path, name: str, pages_text: list[str]) -> bytes:
    import fitz

    path = tmp_path / name
    doc = fitz.open()
    for text in pages_text:
        page = doc.new_page()
        y = 72
        for line in text.splitlines():
            page.insert_text((72, y), line, fontname="china-s", fontsize=12)
            y += 20
    doc.save(str(path))
    doc.close()
    return path.read_bytes()


# ── 安全默认值 ─────────────────────────────────────────────────────────


def test_secure_defaults(monkeypatch):
    from app.config import Settings

    for key in [
        "ADMIN_TOKEN",
        "ALLOW_MOCK_PAYMENT",
        "DEV_AUTH_ENABLED",
        "CORS_ORIGINS",
        "LLM_MAX_FINDINGS",
        "ANONYMOUS_JOBS_PER_HOUR",
        "JOBS_PER_USER_PER_DAY",
        "MAX_ACTIVE_JOBS",
        "MAX_ACTIVE_JOBS_PER_USER",
        "MAX_TOTAL_UPLOAD_MB",
        "MAX_UPLOAD_FILES",
        "MAX_UPLOAD_MB",
        "MAX_PAGES",
        "MAX_BLOCK_CHARS",
        "MAX_TEXT_CHARS",
        "TRUSTED_PROXIES",
    ]:
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None)
    assert settings.admin_token == ""
    assert settings.allow_mock_payment is False
    assert settings.dev_auth_enabled is False
    assert settings.cors_origins and "*" not in settings.cors_origins
    assert "localhost" in settings.cors_origins
    assert settings.llm_max_findings == 10
    assert settings.max_total_upload_mb == 60
    assert settings.max_upload_files == 20
    assert settings.max_block_chars == 50000
    assert settings.max_text_chars == 200000
    assert settings.trusted_proxies == "127.0.0.1,::1"
    assert settings.anonymous_jobs_per_hour == 5
    assert settings.jobs_per_user_per_day == 30
    assert settings.max_active_jobs == 50
    assert settings.max_active_jobs_per_user == 4


def test_admin_rejects_when_admin_token_not_configured(client, settings_env):
    settings_env.admin_token = ""
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 1},
        headers={"X-Admin-Token": "anything"},
    )
    assert resp.status_code == 503


def test_wx_login_rejects_when_dev_auth_disabled(client, settings_env):
    settings_env.dev_auth_enabled = False
    settings_env.wx_appid = ""
    settings_env.wx_secret = ""
    resp = client.post("/api/v1/auth/wx-login", json={"code": "any-code"})
    assert resp.status_code == 503
    settings_env.dev_auth_enabled = True
    assert client.post("/api/v1/auth/wx-login", json={"code": "any-code"}).status_code == 200


def test_cors_wildcard_is_not_echoed(settings_env):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings_env.cors_origins = "*"
    with TestClient(create_app()) as c:
        for origin in ["https://evil.example.net", "http://localhost:5173"]:
            resp = c.options(
                "/api/v1/jobs",
                headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
            )
            assert resp.headers.get("access-control-allow-origin") is None
        # 扩展来源仍走显式正则白名单
        ext = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
        resp = c.options(
            "/api/v1/jobs",
            headers={"Origin": ext, "Access-Control-Request-Method": "POST"},
        )
        assert resp.headers.get("access-control-allow-origin") == ext


def test_admin_code_format_and_collision_retry(client, settings_env, monkeypatch):
    from app import db
    from app.main import create_app  # noqa: F401
    from app.models import RedeemCode
    from app import main as main_mod

    # 预置冲突码，第一次生成会撞上并重试
    with db.get_session_factory()() as session:
        session.add(RedeemCode(code="CG-AAAAAAAAAAAAAAAAAAAAAA"))
        session.commit()

    seq = iter(["AAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBB", "CCCCCCCCCCCCCCCCCCCCCC", "DDDDDDDDDDDDDDDDDDDDDD"])
    monkeypatch.setattr(main_mod.secrets, "token_urlsafe", lambda n: next(seq))
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 2},
        headers={"X-Admin-Token": "test-admin"},
    )
    assert resp.status_code == 200, resp.text
    codes = resp.json()["codes"]
    assert codes == ["CG-BBBBBBBBBBBBBBBBBBBBBB", "CG-CCCCCCCCCCCCCCCCCCCCCC"]
    for code in codes:
        assert len(code) == 25 and code.startswith("CG-")
        assert len(code.removeprefix("CG-")) >= 16


# ── 限流 / 配额 / 上传上限 ─────────────────────────────────────────────


def test_anonymous_hourly_rate_limit(client, settings_env, rental_payload):
    from app.main import _reset_anonymous_limiter

    settings_env.anonymous_jobs_per_hour = 1
    _reset_anonymous_limiter()
    _create_text_job(client, rental_payload)
    resp = _create_text_job(client, rental_payload, expect=429)
    assert resp.status_code == 429


def test_user_daily_quota(client, settings_env, rental_payload):
    settings_env.jobs_per_user_per_day = 2
    token = _login(client, "quota-user")["token"]
    headers = {"Authorization": f"Bearer {token}"}
    _create_text_job(client, rental_payload, headers=headers)
    _create_text_job(client, rental_payload, headers=headers)
    resp = _create_text_job(client, rental_payload, headers=headers, expect=429)
    assert resp.status_code == 429


def test_active_jobs_per_user_and_global_limits(client, settings_env, rental_payload):
    settings_env.worker_inline = False
    settings_env.max_active_jobs_per_user = 1
    token = _login(client, "active-user")["token"]
    headers = {"Authorization": f"Bearer {token}"}
    _create_text_job(client, rental_payload, headers=headers)
    assert _create_text_job(client, rental_payload, headers=headers, expect=429).status_code == 429

    # 全局活跃任务上限：已有 1 个排队任务时，再创建即被拒
    settings_env.max_active_jobs = 1
    assert _create_text_job(client, rental_payload, expect=429).status_code == 429


def test_upload_file_count_and_total_size_limits(client, settings_env, tmp_path):
    settings_env.worker_inline = False
    settings_env.max_upload_files = 2
    pdf = _make_pdf_bytes(tmp_path, "c.pdf", ["第一条 押金5000元，租赁期满后押金不予退还。"])

    resp = client.post(
        "/api/v1/jobs",
        files=[
            ("file", ("a.pdf", pdf, "application/pdf")),
            ("file", ("b.pdf", pdf, "application/pdf")),
        ],
    )
    assert resp.status_code == 202, resp.text
    created = resp.json()
    job_id, job_headers = created["job_id"], _job_headers(created)

    # 第三次上传（新任务）超过单次文件数上限
    too_many = client.post(
        "/api/v1/jobs",
        files=[("file", (f"{i}.pdf", pdf, "application/pdf")) for i in range(3)],
    )
    assert too_many.status_code == 400

    # 追加后累计文件数超过上限
    over_append = client.post(
        "/api/v1/jobs",
        data={"job_id": job_id},
        files=[("file", ("c.pdf", pdf, "application/pdf"))],
        headers=job_headers,
    )
    assert over_append.status_code == 400

    # 总大小上限（单任务）
    settings_env.max_total_upload_mb = 1
    big1 = b"%PDF-1.4\n" + b"0" * (600 * 1024)
    big2 = b"%PDF-1.4\n" + b"1" * (600 * 1024)
    created = client.post(
        "/api/v1/jobs", files=[("file", ("big1.pdf", big1, "application/pdf"))]
    )
    assert created.status_code == 202, created.text
    big_created = created.json()
    big_job, big_headers = big_created["job_id"], _job_headers(big_created)
    files_before = len(list(Path(settings_env.upload_dir).iterdir()))
    over_size = client.post(
        "/api/v1/jobs",
        data={"job_id": big_job},
        files=[("file", ("big2.pdf", big2, "application/pdf"))],
        headers=big_headers,
    )
    assert over_size.status_code == 400
    assert len(list(Path(settings_env.upload_dir).iterdir())) == files_before


# ── 追加状态机与文件唯一性 ─────────────────────────────────────────────


def test_append_rejected_for_text_job_and_busy_status(client, settings_env, tmp_path, rental_payload):
    from app import db
    from app.models import Job, utcnow

    pdf = _make_pdf_bytes(tmp_path, "c.pdf", ["第一条 押金5000元，租赁期满后押金不予退还。"])
    import hashlib

    text_created = _create_text_job_created(client, rental_payload)
    text_job = text_created["job_id"]
    resp = client.post(
        "/api/v1/jobs",
        data={"job_id": text_job},
        files=[("file", ("c.pdf", pdf, "application/pdf"))],
        headers=_job_headers(text_created),
    )
    assert resp.status_code == 400

    busy_token = "busy-token"
    for status in ["parsing", "reviewing"]:
        with db.get_session_factory()() as session:
            job = Job(
                user_id="",
                source="file",
                file_path=json.dumps([str(tmp_path / "x.pdf")]),
                filename="x.pdf",
                status=status,
                revision=0,
                access_token_hash=hashlib.sha256(busy_token.encode()).hexdigest(),
                expires_at=utcnow() + dt.timedelta(days=1),
            )
            session.add(job)
            session.commit()
            job_id = job.id
        resp = client.post(
            "/api/v1/jobs",
            data={"job_id": job_id},
            files=[("file", ("c.pdf", pdf, "application/pdf"))],
            headers={"X-Job-Token": busy_token},
        )
        assert resp.status_code == 409


def test_append_uses_unique_filenames_and_increments_revision(client, settings_env, tmp_path):
    settings_env.worker_inline = False
    pdf = _make_pdf_bytes(tmp_path, "c.pdf", ["第一条 押金5000元，租赁期满后押金不予退还。"])
    created = client.post(
        "/api/v1/jobs", files=[("file", ("same.pdf", pdf, "application/pdf"))]
    )
    assert created.status_code == 202
    created_body = created.json()
    job_id, job_headers = created_body["job_id"], _job_headers(created_body)

    for _ in range(2):
        resp = client.post(
            "/api/v1/jobs",
            data={"job_id": job_id},
            files=[("file", ("same.pdf", pdf, "application/pdf"))],
            headers=job_headers,
        )
        assert resp.status_code == 202, resp.text

    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        paths = json.loads(job.file_path)
        assert len(paths) == 3
        assert len(set(paths)) == 3
        assert all(Path(p).exists() for p in paths)
        assert job.revision == 2
        assert job.status == "queued"
        assert job.expires_at is not None


# ── 失败任务清理 / expires_at ──────────────────────────────────────────


def test_failed_job_clears_payload_and_has_expiry(client, settings_env, rental_payload):
    from app import db
    from app.models import Job
    from app.services.pipeline import process_job

    settings_env.worker_inline = False
    job_id = _create_text_job(client, rental_payload)
    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        assert job.payload is not None
        assert job.expires_at is not None  # 创建即有过期时间
        job.payload = {"blocks": []}
        session.commit()

    process_job(job_id, settings_env)
    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        assert job.status == "failed"
        assert job.error
        assert job.payload is None
        assert job.expires_at is not None


# ── 并发原子性：配对码 / 兑换码 ────────────────────────────────────────


def _run_concurrently(fn, n=2):
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(lambda _: fn(), range(n)))


def test_pair_code_concurrent_single_use(client):
    code = client.post("/api/v1/auth/pair-code").json()["code"]
    statuses = _run_concurrently(
        lambda: client.post("/api/v1/auth/pair", json={"code": code}).status_code
    )
    assert sorted(statuses) == [200, 400]


def test_redeem_code_concurrent_single_use(client, rental_payload):
    settings_env_headers = {"X-Admin-Token": "test-admin"}
    code = client.post(
        "/api/v1/admin/redeem-codes", json={"count": 1}, headers=settings_env_headers
    ).json()["codes"][0]
    created_a = _create_text_job_created(client, rental_payload)
    created_b = _create_text_job_created(client, rental_payload)
    job_a, headers_a = created_a["job_id"], _job_headers(created_a)
    job_b, headers_b = created_b["job_id"], _job_headers(created_b)

    # 分别对两个任务并发兑换同一个码
    def redeem_a():
        return client.post(
            f"/api/v1/jobs/{job_a}/redeem", json={"code": code}, headers=headers_a
        ).status_code

    def redeem_b():
        return client.post(
            f"/api/v1/jobs/{job_b}/redeem", json={"code": code}, headers=headers_b
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(redeem_a)
        fb = pool.submit(redeem_b)
        statuses = [fa.result(), fb.result()]
    assert sorted(statuses) == [200, 400]
    unlocked = [
        job
        for job, hdrs in ((job_a, headers_a), (job_b, headers_b))
        if client.get(f"/api/v1/jobs/{job}", headers=hdrs).json()["report"]["unlocked"]
    ]
    assert len(unlocked) == 1


# ── 埋点 props 限制 / LLM 引用校验加固 ─────────────────────────────────


def test_event_props_validation(client):
    bad_payloads = [
        {f"k{i}": 1 for i in range(11)},
        {"nested": {"a": 1}},
        {"s": "x" * 201},
        {f"k{i}": "x" * 100 for i in range(10)},
    ]
    for props in bad_payloads:
        resp = client.post("/api/v1/events", json={"name": "test", "props": props})
        assert resp.status_code == 422, props
    ok = client.post("/api/v1/events", json={"name": "test", "props": {"files": 2, "ok": True}})
    assert ok.status_code == 202


def test_llm_findings_min_quote_cap_and_dedupe():
    from app.parse import PageText
    from app.rules import load_rules, rules_by_id
    from app.services.pipeline import _verify_llm_findings

    lines = [f"第{i}条甲方有权提前收回房屋无需通知乙方并没收押金。" for i in range(1, 7)]
    pages = [PageText(page_no=1, text="\n".join(lines))]
    rules_map = rules_by_id(load_rules())
    raw = [
        {"rule_id": "LLM", "level": "high", "quote": "押金", "page_no": 1, "title": "短串"},
        {"rule_id": "LLM", "level": "high", "quote": lines[0][:18], "page_no": 1, "title": "q1"},
        {"rule_id": "LLM", "level": "high", "quote": lines[0][:18], "page_no": 1, "title": "dup"},
        {"rule_id": "LLM", "level": "medium", "quote": lines[1][:18], "page_no": 1, "title": "q2"},
        {"rule_id": "LLM", "level": "medium", "quote": lines[2][:18], "page_no": 1, "title": "q3"},
        {"rule_id": "LLM", "level": "low", "quote": lines[3][:18], "page_no": 1, "title": "q4"},
    ]
    out = _verify_llm_findings(raw, pages, rules_map, max_findings=3)
    assert len(out) == 3
    assert [r["title"] for r in out] == ["q1", "q2", "q3"]
    assert all(len(r["quote"]) >= 10 for r in out)


def test_pair_code_token_and_paired_token_share_user_jobs(client, rental_payload):
    """浏览器扩展契约：pair-code 匿名首次返回 web token；pair 换到的 token 同用户且共享任务权限。"""
    pc = client.post("/api/v1/auth/pair-code").json()
    assert pc["token"] and pc["user_id"]
    web_headers = {"Authorization": f"Bearer {pc['token']}"}

    # web token 创建任务
    web_job = _create_text_job(client, rental_payload, headers=web_headers)

    # 扩展配对换取 extension token，同用户
    paired = client.post("/api/v1/auth/pair", json={"code": pc["code"]})
    assert paired.status_code == 200
    paired_body = paired.json()
    assert paired_body["user_id"] == pc["user_id"]
    ext_headers = {"Authorization": f"Bearer {paired_body['token']}"}

    # 同一用户的两个 token 均可读同一任务（归属一致）
    assert client.get(f"/api/v1/jobs/{web_job}", headers=web_headers).status_code == 200
    assert client.get(f"/api/v1/jobs/{web_job}", headers=ext_headers).status_code == 200

    # 已带 web token 生成新配对码：仍返回本用户有效 token（兼容 Web 二次点击），同用户
    pc2 = client.post("/api/v1/auth/pair-code", headers=web_headers).json()
    assert pc2["user_id"] == pc["user_id"]
    assert pc2["token"]
    web_headers2 = {"Authorization": f"Bearer {pc2['token']}"}
    # 新 web token 与扩展 token 同用户、共享任务权限；旧 token 继续有效
    paired2 = client.post("/api/v1/auth/pair", json={"code": pc2["code"]}).json()
    assert paired2["user_id"] == pc["user_id"]
    for tok in (pc["token"], pc2["token"], paired2["token"]):
        headers = {"Authorization": f"Bearer {tok}"}
        assert client.get(f"/api/v1/jobs/{web_job}", headers=headers).status_code == 200
        check_pc = client.post("/api/v1/auth/pair-code", headers=headers).json()
        assert check_pc["user_id"] == pc["user_id"]
    assert web_headers2["Authorization"].split(" ", 1)[1] == pc2["token"]


# ── 复审后新增修复回归 ─────────────────────────────────────────────────


def test_trusted_proxy_uses_real_client_ip_and_ignores_spoofed_left_entries(
    client, settings_env, rental_payload
):
    """受信反代场景：取 XFF 最右侧真实客户端 IP；客户端伪造的左侧项无效。"""
    from app.main import _reset_anonymous_limiter

    settings_env.worker_inline = True
    settings_env.anonymous_jobs_per_hour = 1
    settings_env.trusted_proxies = "testclient"
    _reset_anonymous_limiter()

    # 最右侧是反代追加的真实客户端 203.0.113.10；左侧 198.51.100.99 是伪造项
    first = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.10"},
    )
    assert first.status_code == 202, first.text
    # 换一个伪造左侧项仍识别为同一真实客户端，命中 429
    second = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"X-Forwarded-For": "198.51.100.100, 203.0.113.10"},
    )
    assert second.status_code == 429
    # 不同真实客户端允许创建（配额用完后仍可验证不同 key）
    settings_env.anonymous_jobs_per_hour = 2
    other = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"X-Forwarded-For": "203.0.113.11"},
    )
    assert other.status_code == 202


def test_untrusted_peer_cannot_spoof_xff_client_ip(client, settings_env, rental_payload):
    """未受信直连来源忽略 XFF，换伪造头无法绕过匿名限流。"""
    from app.main import _reset_anonymous_limiter

    settings_env.anonymous_jobs_per_hour = 1
    settings_env.trusted_proxies = "127.0.0.1,::1"
    _reset_anonymous_limiter()

    first = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert first.status_code == 202
    second = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"X-Forwarded-For": "203.0.113.99"},
    )
    assert second.status_code == 429


def test_anonymous_limiter_prunes_stale_keys(client, settings_env, rental_payload):
    """_ANON_HITS 中过期窗口的 key 会被清理，避免内存持续增长。"""
    import time

    import app.main as main_mod

    settings_env.anonymous_jobs_per_hour = 100
    with main_mod._ANON_LOCK:
        main_mod._ANON_HITS["expired-key"] = [time.time() - 7200]
        main_mod._ANON_HITS["fresh-key"] = [time.time()]
    _create_text_job(client, rental_payload)
    with main_mod._ANON_LOCK:
        assert "expired-key" not in main_mod._ANON_HITS
        assert "fresh-key" in main_mod._ANON_HITS


def test_init_db_migrates_legacy_jobs_table_without_revision(tmp_path):
    """旧库 jobs 表缺少 revision 列时，init_db 幂等补列且历史行默认 0。"""
    from sqlalchemy import create_engine, inspect, text

    from app import db

    url = f"sqlite+pysqlite:///{tmp_path / 'legacy.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE jobs (id VARCHAR(32) PRIMARY KEY, "
                "user_id VARCHAR(64) NOT NULL DEFAULT '')"
            )
        )
        conn.execute(text("INSERT INTO jobs (id, user_id) VALUES ('legacy-job', '')"))
    engine.dispose()

    db.init_db(url)
    db.init_db(url)  # 幂等
    with db.get_engine().connect() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns("jobs")}
        assert "revision" in columns
        revision = conn.execute(
            text("SELECT revision FROM jobs WHERE id = 'legacy-job'")
        ).scalar_one()
        assert revision == 0


def test_text_payload_char_limits(client, settings_env):
    """text_payload 单块与总字符数超限被拒绝。"""
    settings_env.max_block_chars = 10
    settings_env.max_text_chars = 15
    over_block = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(
                {"blocks": [{"page_no": 1, "text": "x" * 11}], "filename": "a.txt"}
            )
        },
    )
    assert over_block.status_code == 400
    over_total = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(
                {
                    "blocks": [
                        {"page_no": 1, "text": "x" * 10},
                        {"page_no": 2, "text": "y" * 10},
                    ],
                    "filename": "a.txt",
                }
            )
        },
    )
    assert over_total.status_code == 400


def test_anonymous_append_counts_toward_rate_limit(client, settings_env):
    """匿名追加同样消耗小时限流（先创建 1 次，再追加即 429）。"""
    from app.main import _reset_anonymous_limiter

    settings_env.worker_inline = False
    settings_env.anonymous_jobs_per_hour = 1
    settings_env.trusted_proxies = "127.0.0.1,::1"
    _reset_anonymous_limiter()
    created = client.post(
        "/api/v1/jobs",
        files=[("file", ("a.pdf", b"%PDF-1.4\n", "application/pdf"))],
    )
    assert created.status_code == 202, created.text
    created_body = created.json()
    job_id = created_body["job_id"]
    appended = client.post(
        "/api/v1/jobs",
        data={"job_id": job_id},
        files=[("file", ("b.pdf", b"%PDF-1.4\n", "application/pdf"))],
        headers=_job_headers(created_body),
    )
    assert appended.status_code == 429


def test_user_append_counts_toward_quota(client, settings_env):
    """登录用户追加也检查配额：日创建配额已满时拒绝追加。"""
    settings_env.worker_inline = False
    settings_env.jobs_per_user_per_day = 1
    user = _login(client, "append-quota-user")
    headers = {"Authorization": f"Bearer {user['token']}"}
    created = client.post(
        "/api/v1/jobs",
        headers=headers,
        files=[("file", ("a.pdf", b"%PDF-1.4\n", "application/pdf"))],
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["job_id"]
    appended = client.post(
        "/api/v1/jobs",
        headers=headers,
        data={"job_id": job_id},
        files=[("file", ("b.pdf", b"%PDF-1.4\n", "application/pdf"))],
    )
    assert appended.status_code == 429
