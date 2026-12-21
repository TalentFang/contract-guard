"""M2 B 线（埋点漏斗）验收测试：协议/校验/防伪/幂等/迁移/查询/清理/安全边界。"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import inspect, text


def _events(client, payload, headers=None):
    return client.post("/api/v1/events", json=payload, headers=headers or {})


def _db_rows():
    from app import db
    from app.models import Event

    with db.get_session_factory()() as session:
        return session.query(Event).order_by(Event.id.asc()).all()


def _insert_event(
    *,
    name: str,
    anon_id: str | None = None,
    created_at: dt.datetime | None = None,
    source: str = "web",
    event_id: str | None = None,
    utm_source: str | None = None,
    job_ref: str | None = None,
    props: dict | None = None,
    occurred_at: dt.datetime | None = None,
):
    from app import db
    from app.models import Event, utcnow

    with db.get_session_factory()() as session:
        row = Event(
            name=name,
            event_id=event_id or f"test-{name}-{dt.datetime.now().timestamp()}-{id(object())}",
            source=source,
            anon_id=anon_id,
            created_at=created_at or utcnow(),
            utm_source=utm_source,
            job_ref=job_ref,
            occurred_at=occurred_at,
            props=props or {},
        )
        session.add(row)
        session.commit()
        return row.id


def _make_job(client, text="第一条 租赁期限：一年。\n第二条 押金：5000元不予退还。"):
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps({"blocks": [{"page_no": 1, "text": text}], "filename": "a.txt"})},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


# ── 事件协议 ──


def test_event_validation_400_and_413(client, monkeypatch):
    assert _events(client, {"name": ""}).status_code == 400
    assert _events(client, {"name": "x" * 41}).status_code == 400
    assert _events(client, {"name": "visit", "event_id": "bad id!"}).status_code == 400
    assert _events(client, {"name": "visit", "props": "not-object"}).status_code == 400
    assert _events(client, {"name": "visit", "props": {"a": {"nested": 1}}}).status_code == 400
    assert _events(client, {"name": "visit", "props": {f"k{i}": 1 for i in range(11)}}).status_code == 400
    assert _events(client, {"name": "visit", "props": {"x": "a" * 201}}).status_code == 400
    assert _events(client, {"name": "visit", "props": {"x": "y" * 1100}}).status_code == 400
    assert _events(client, {"name": "visit", "utm": "not-object"}).status_code == 400
    assert _events(client, {"name": "visit", "occurred_at": "not-a-date"}).status_code == 400
    assert _events(client, {"name": "visit", "job_id": 123}).status_code == 400
    assert _events(client, {"name": "visit", "job_id": "x" * 33}).status_code == 400
    assert client.post("/api/v1/events", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400
    # 请求体 >16KB -> 413
    big = {"name": "visit", "padding": "x" * 20000}
    assert client.post("/api/v1/events", content=json.dumps(big).encode(), headers={"Content-Type": "application/json"}).status_code == 413


def test_event_whitelist_legacy_mapping_and_ignored(client):
    # 旧事件名映射到新漏斗事件
    r = _events(client, {"name": "web_open", "client_id": "anon_0123456789abcdef", "path": "/upload"})
    assert r.status_code == 202 and r.json() == {"ok": True}
    r = _events(client, {"event": "upload", "props": {"file_type": "pdf", "size_kb": 12, "job_id": "j", "filename": "secret.pdf"}})
    assert r.status_code == 202
    # 未知事件 & 客户端伪造服务端权威事件 -> 202 ignored 不落库
    for payload in (
        {"name": "unknown_event_xyz"},
        {"name": "upload_success"},
        {"name": "report_done"},
        {"name": "unlock"},
        {"name": "redeem_success"},
    ):
        r = _events(client, payload)
        assert r.status_code == 202
        assert r.json().get("ignored") is True
    rows = _db_rows()
    names = [r.name for r in rows]
    assert names == ["visit", "upload_start"]
    assert rows[0].anon_id == "anon_0123456789abcdef"
    assert rows[0].page_path == "/upload"
    assert rows[1].props == {"file_type": "pdf", "size_kb": 12}


def test_event_privacy_normalization(client):
    payload = {
        "name": "visit",
        "anon_id": "anon_0123456789abcdef",
        "session_id": "sess_0123456789abcdef",
        "page_path": "/report/abc?token=SECRET#frag",
        "referrer": "https://Example.COM/some/path?token=abc#x",
        "utm_source": "xiaohongshu",
        "utm_medium": "note",
        "utm_campaign": "camp_1",
        "utm_term": "bad value!",
        "utm_content": "CG-ABCDEFGHIJKLMNOPQRSTUVWX",
        "props": {
            "scenario": "rental",
            "file_type": "pdf",
            "size_kb": 12.5,
            "mock": True,
            "channel": "wx",
            "filename": "secret.pdf",
            "job_id": "abc",
            "user_id": "u1",
            "token": "tok",
            "content": "contract text",
        },
        "source": "server",  # 客户端伪造来源必须被忽略
    }
    r = _events(client, payload, headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 202
    row = _db_rows()[-1]
    assert row.source == "web"
    assert row.page_path == "/report/abc"
    assert row.referrer == "https://example.com"
    assert row.utm_source == "xiaohongshu"
    assert row.utm_term is None and row.utm_content is None
    assert row.props == {
        "scenario": "rental", "file_type": "pdf", "size_kb": 12, "mock": True, "channel": "wx",
    }
    assert row.user_id is None and row.job_id is None
    # 路径/参数中敏感片段一律置空
    r = _events(client, {"name": "visit", "page_path": "/x?job_id=123", "utm_source": "CG-ABCDEFGHIJKLMNOPQRSTUV"})
    assert r.status_code == 202
    row = _db_rows()[-1]
    assert row.page_path == "/x"
    assert row.utm_source is None
    # 非法 anon_id 置空
    _events(client, {"name": "visit", "anon_id": "short", "client_id": "bad id"})
    assert _db_rows()[-1].anon_id is None


def test_source_derivation_and_spoof(client, settings_env):
    valid_ext = "chrome-extension://" + "a" * 32
    _events(client, {"name": "visit", "source": "web"}, headers={"Origin": valid_ext})
    assert _db_rows()[-1].source == "extension"
    # 非法/任意扩展 origin 不派发 extension；配置白名单后仅列出的 ID 生效
    _events(client, {"name": "visit"}, headers={"Origin": "chrome-extension://abcdefghijklmnop"})
    assert _db_rows()[-1].source == "unknown"
    _events(client, {"name": "visit"}, headers={"Origin": "chrome-extension://" + "b" * 32})
    assert _db_rows()[-1].source == "extension"
    # P2 回归：带 path/query/fragment 或非法 moz UUID 的 Origin 不得记为 extension
    for bad_origin in (
        "chrome-extension://" + "a" * 32 + "/x",
        "chrome-extension://" + "a" * 32 + "?x=1",
        "chrome-extension://" + "a" * 32 + "#frag",
        "chrome-extension://user@" + "a" * 32,
        "moz-extension://zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz",
        "moz-extension://123e4567-e89b-12d3-a456-426614174000/foo",
    ):
        _events(client, {"name": "visit"}, headers={"Origin": bad_origin})
        assert _db_rows()[-1].source == "unknown", f"非法 extension Origin 应记 unknown: {bad_origin}"
    valid_moz = "moz-extension://123e4567-e89b-12d3-a456-426614174000"
    _events(client, {"name": "visit"}, headers={"Origin": valid_moz})
    assert _db_rows()[-1].source == "extension"
    settings_env.analytics_extension_ids = "b" * 32
    try:
        _events(client, {"name": "visit"}, headers={"Origin": valid_ext})
        assert _db_rows()[-1].source == "unknown"
        _events(client, {"name": "visit"}, headers={"Origin": "chrome-extension://" + "b" * 32})
        assert _db_rows()[-1].source == "extension"
    finally:
        settings_env.analytics_extension_ids = ""
    _events(client, {"name": "visit"}, headers={"X-CG-Client": "miniprogram"})
    assert _db_rows()[-1].source == "miniprogram"
    # 带 Origin 时忽略 X-CG-Client
    _events(client, {"name": "visit"}, headers={"Origin": "http://localhost:5173", "X-CG-Client": "miniprogram"})
    assert _db_rows()[-1].source == "web"
    _events(client, {"name": "visit"}, headers={"Origin": "https://evil.example"})
    assert _db_rows()[-1].source == "unknown"
    _events(client, {"name": "visit"})
    assert _db_rows()[-1].source == "unknown"


def test_event_id_dedup(client):
    p = {"name": "visit", "event_id": "evt_0123456789abcdef"}
    assert _events(client, p).status_code == 202
    assert _events(client, p).status_code == 202
    assert len(_db_rows()) == 1


def test_event_job_association_ownership_and_legacy_auth(client, rental_payload):
    # 匿名任务：无 token 可凭 job_id 关联，但只存 track_id
    created = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload)},
    ).json()
    job_id = created["job_id"]
    track_id = created["track_id"]
    assert track_id and track_id != job_id and len(track_id) == 32
    _events(client, {"name": "visit", "job_id": job_id})
    row = _db_rows()[-1]
    assert row.job_id is None and row.job_ref == track_id

    # 有主任务：无 token / 错 token / 非本人不关联，且不返回 403/401
    pair = client.post("/api/v1/auth/pair-code").json()
    owner_token = pair["token"]
    owned = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload)},
        headers={"Authorization": f"Bearer {owner_token}"},
    ).json()
    _events(client, {"name": "visit", "job_id": owned["job_id"]})
    assert _db_rows()[-1].job_ref is None
    _events(client, {"name": "visit", "job_id": owned["job_id"]}, headers={"Authorization": "Bearer wrong"})
    assert _db_rows()[-1].job_ref is None
    # track_id 是随机 128bit capability：匿名任务/有主任务均可凭 track_id 关联（无需 Bearer）
    _events(client, {"name": "visit", "track_id": owned["track_id"]})
    assert _db_rows()[-1].job_ref == owned["track_id"]
    _events(client, {"name": "visit", "track_id": owned["track_id"]}, headers={"Authorization": "Bearer wrong"})
    assert _db_rows()[-1].job_ref == owned["track_id"]
    _events(client, {"name": "visit", "track_id": owned["track_id"]}, headers={"Authorization": f"Bearer {owner_token}"})
    assert _db_rows()[-1].job_ref == owned["track_id"]


def test_server_authoritative_events_once_each(client, settings_env):
    job = _make_job(client)
    rows = [r for r in _db_rows() if r.job_ref == job["track_id"]]
    names = [r.name for r in rows]
    assert "upload_success" in names and "report_done" in names
    assert names.count("upload_success") == 1
    assert names.count("report_done") == 1
    for r in rows:
        assert r.event_id == f"srv:{r.name}:{job['track_id']}"
        assert r.user_id is None and r.job_id is None
        assert r.source in {"web", "unknown", "server"}
    # GET job 返回 track_id 且稳定
    got = client.get(f"/api/v1/jobs/{job['job_id']}").json()
    assert got["track_id"] == job["track_id"]
    # 解锁（mock pay）只记录一次 unlock
    client.post(f"/api/v1/jobs/{job['job_id']}/mock-pay")
    client.post(f"/api/v1/jobs/{job['job_id']}/mock-pay")
    unlocks = [r for r in _db_rows() if r.name == "unlock" and r.job_ref == job["track_id"]]
    assert len(unlocks) == 1


def test_redeem_unlock_event(client, settings_env):
    job = _make_job(client)
    code = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 1},
        headers={"X-Admin-Token": "test-admin"},
    ).json()["codes"][0]
    assert client.post(f"/api/v1/jobs/{job['job_id']}/redeem", json={"code": code}).status_code == 200
    unlocks = [r for r in _db_rows() if r.name == "unlock" and r.job_ref == job["track_id"]]
    assert len(unlocks) == 1
    assert all(r.user_id is None for r in _db_rows())


def test_events_rate_limit(client, monkeypatch):
    from app import main as main_mod

    monkeypatch.setitem(main_mod._RATE_LIMITS, "events", (2, 60.0))
    assert _events(client, {"name": "visit"}).status_code == 202
    assert _events(client, {"name": "visit"}).status_code == 202
    assert _events(client, {"name": "visit"}).status_code == 429


# ── 迁移与清理 ──


def test_migration_from_m1_schema_backfills_and_scrubs_once(tmp_path):
    from sqlalchemy import create_engine

    from app import db

    old_url = f"sqlite+pysqlite:///{tmp_path / 'old.db'}"
    engine = create_engine(old_url)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE jobs (id VARCHAR(32) PRIMARY KEY, user_id VARCHAR(64) DEFAULT '', "
            "source VARCHAR(12) DEFAULT 'file', filename VARCHAR(255) DEFAULT '', "
            "mime VARCHAR(100) DEFAULT '', file_path TEXT DEFAULT '', file_size INTEGER DEFAULT 0, "
            "payload JSON, scenario VARCHAR(20) DEFAULT 'auto', status VARCHAR(20) DEFAULT 'queued', "
            "stage VARCHAR(30) DEFAULT 'queued', progress INTEGER DEFAULT 0, error TEXT, "
            "engine_mode VARCHAR(30), degrade_reason VARCHAR(120), delete_token VARCHAR(64) DEFAULT '', "
            "page_count INTEGER DEFAULT 0, revision INTEGER DEFAULT 0 NOT NULL, "
            "created_at DATETIME, started_at DATETIME, finished_at DATETIME, expires_at DATETIME)"
        ))
        conn.execute(text(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(40), "
            "user_id VARCHAR(64), job_id VARCHAR(32), utm_source VARCHAR(80), utm_medium VARCHAR(80), "
            "utm_campaign VARCHAR(120), props JSON, created_at DATETIME)"
        ))
        conn.execute(text("INSERT INTO jobs (id, created_at) VALUES ('j1', '2026-01-01 00:00:00')"))
        conn.execute(text(
            "INSERT INTO events (name, user_id, job_id, utm_source, props, created_at) "
            "VALUES ('upload', 'u-secret', 'j-secret', 'src', '{\"filename\":\"x.pdf\"}', '2026-01-01 00:00:00')"
        ))
    engine.dispose()

    db.init_db(old_url)
    inspector = inspect(db.get_engine())
    event_cols = {c["name"] for c in inspector.get_columns("events")}
    assert {"event_id", "source", "anon_id", "session_id", "job_ref", "occurred_at", "page_path", "referrer", "utm_term", "utm_content"} <= event_cols
    job_cols = {c["name"] for c in inspector.get_columns("jobs")}
    assert {"analytics_id", "anon_id", "session_id"} <= job_cols
    from app.models import Event, Job

    with db.get_session_factory()() as session:
        job = session.get(Job, "j1")
        assert job.analytics_id and len(job.analytics_id) == 32
        first_track = job.analytics_id
        old_event = session.query(Event).first()
        assert old_event.name == "upload"
        assert old_event.props == {}
        assert old_event.user_id is None and old_event.job_id is None and old_event.utm_source is None
        # 写入 M2 新事件后再 init_db（幂等），新事件不得被历史清理误删
        session.add(Event(name="visit", event_id="evt_m2_after_migrate", anon_id="anon_0123456789abcdef", props={"scenario": "rental"}))
        session.commit()
    db.init_db(old_url)
    with db.get_session_factory()() as session:
        assert session.get(Job, "j1").analytics_id == first_track
        new_event = session.query(Event).filter(Event.event_id == "evt_m2_after_migrate").one()
        assert new_event.props == {"scenario": "rental"}
        assert new_event.anon_id == "anon_0123456789abcdef"


def test_event_cleanup_180d_boundary_idempotent_and_isolated(client, settings_env, rental_payload):
    from app import db
    from app.models import Event, Job, utcnow
    from app.services.analytics import cleanup_expired_events

    now = utcnow()
    old_id = _insert_event(name="visit", anon_id="anon_old_0123456789", created_at=now - dt.timedelta(days=181), event_id="evt_old_00000001")
    _insert_event(name="visit", anon_id="anon_new_0123456789", created_at=now - dt.timedelta(days=179), event_id="evt_new_00000001")
    removed = cleanup_expired_events(settings_env)
    assert removed == 1
    with db.get_session_factory()() as session:
        assert session.get(Event, old_id) is None
        assert session.query(Event).filter(Event.event_id == "evt_new_00000001").count() == 1
    assert cleanup_expired_events(settings_env) == 0  # 幂等
    # 隔离：清理事件不影响过期任务清理路径，任务仍按 retention_days 处理
    job = _make_job(client)
    assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 200


# ── 管理员查询 ──


def _seed_funnel(now: dt.datetime | None = None):
    now = now or dt.datetime(2026, 12, 20, 12, 0, 0)
    # u1: 完整漏斗 visit -> upload_start -> upload_success -> report_done -> paywall_view -> unlock
    # u2: visit -> upload_start -> upload_success -> report_done
    # u3..u6: 仅 visit（4 人）
    for i, steps in enumerate(
        (
            ["visit", "upload_start", "upload_success", "report_done", "paywall_view", "unlock"],
            ["visit", "upload_start", "upload_success", "report_done"],
            ["visit"], ["visit"], ["visit"], ["visit"],
        ),
        start=1,
    ):
        for j, name in enumerate(steps):
            _insert_event(
                name=name,
                anon_id=f"anon_u{i}_0123456789ab",
                created_at=now - dt.timedelta(hours=6) + dt.timedelta(minutes=j * 5),
                event_id=f"evt_u{i}_{j}_000001",
                utm_source="xiaohongshu" if i <= 2 else "direct",
            )


def test_admin_funnel_and_summary(client, settings_env):
    _seed_funnel()
    headers = {"X-Admin-Token": "test-admin"}
    saved_k = settings_env.analytics_min_cohort_size
    settings_env.analytics_min_cohort_size = 0
    r = client.get("/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&window_days=7&daily=1", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["min_cohort_size"] == 0
    assert [s["step"] for s in data["steps"]] == [
        "visit", "upload_start", "upload_success", "report_done", "paywall_view", "unlock",
    ]
    counts = {s["step"]: s["users"] for s in data["steps"]}
    assert counts == {
        "visit": 6, "upload_start": 2, "upload_success": 2,
        "report_done": 2, "paywall_view": 1, "unlock": 1,
    }
    assert data["steps"][1]["conversion_from_visit"] == round(2 / 6, 6)
    assert data["steps"][4]["conversion_from_prev"] == 0.5
    assert data["daily"][0]["date"] == "2026-12-20"
    assert data["daily"][0]["visit_users"] == 6

    # 过滤 utm_source=xiaohongshu -> 仅 u1,u2（K=0 可见）
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&utm_source=xiaohongshu",
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["steps"][0]["users"] == 2

    # 窗口过短：0 天不允许；window_days=1 仍命中（都在同日）
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&window_days=1",
        headers=headers,
    )
    assert r.json()["steps"][5]["users"] == 1

    r = client.get("/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20", headers=headers)
    assert r.status_code == 200
    summary = r.json()
    assert summary["total_events"] == 14
    assert summary["unique_users"] == 6
    assert summary["by_name"]["visit"]["users"] == 6
    assert "anon_u1_0123456789ab" not in json.dumps(summary)
    settings_env.analytics_min_cohort_size = saved_k
    try:
        # PM 最终 K=5 口径：整体漏斗 steps 不因过滤后 2 人 < K 置空，仍精确可见
        r = client.get(
            "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&utm_source=xiaohongshu",
            headers=headers,
        )
        filtered = r.json()
        assert filtered["steps"][0]["users"] == 2
        assert filtered["visit_users"] == 2
        assert filtered["suppressed"] is False and filtered["suppressed_dimensions"] == []
        # 汇总：总计始终精确可见；by_name 含 unlock=1/upload_start=2 小桶 -> 整维隐藏；
        # top_utm 两桶 2/4 均 <K -> 整维隐藏；by_source=全部 6 人 >=K -> 正常显示
        r = client.get("/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20", headers=headers)
        summary = r.json()
        assert summary["total_events"] == 14 and summary["unique_users"] == 6
        assert summary["totals_suppressed"] is False
        assert summary["suppressed"] is True
        assert summary["by_name"] == {}
        assert "by_name" in summary["suppressed_dimensions"]
        assert summary["top_utm"] == []
        assert "top_utm" in summary["suppressed_dimensions"]
        assert summary["by_source"]["web"]["users"] == 6
        assert summary["by_source"]["web"]["events"] == 14
        assert "suppressed_users" not in summary
        assert "suppressed_visit_users" not in summary
    finally:
        settings_env.analytics_min_cohort_size = saved_k


def test_admin_small_cohort_suppression(client, settings_env):
    _seed_funnel()
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&utm_source=xiaohongshu",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    # 整体漏斗始终精确可见（2 人队列各步骤精确）
    assert data["visit_users"] == 2
    counts = {step["step"]: step["users"] for step in data["steps"]}
    assert counts == {
        "visit": 2, "upload_start": 2, "upload_success": 2,
        "report_done": 2, "paywall_view": 1, "unlock": 1,
    }
    assert all(step["raw_users"] is not None for step in data["steps"])
    assert data["suppressed"] is False
    assert data["suppressed_dimensions"] == []
    assert data["suppressed_cells"] == 0
    assert "suppressed_visit_users" not in data
    assert "raw_visit_users" not in data


def test_admin_auth_rate_limit_and_query_validation(client, settings_env, monkeypatch):
    from app import main as main_mod

    # 未配置 admin token -> 503
    monkeypatch.setattr(settings_env, "admin_token", "")
    assert client.get("/api/v1/admin/analytics/funnel", headers={"X-Admin-Token": "x"}).status_code == 503
    monkeypatch.setattr(settings_env, "admin_token", "test-admin")
    assert client.get("/api/v1/admin/analytics/funnel").status_code == 401
    assert client.get("/api/v1/admin/analytics/funnel", headers={"X-Admin-Token": "wrong"}).status_code == 401
    # 日期校验
    h = {"X-Admin-Token": "test-admin"}
    assert client.get("/api/v1/admin/analytics/funnel?date_from=2026-13-01", headers=h).status_code == 400
    assert client.get("/api/v1/admin/analytics/funnel?date_from=2026-12-31&date_to=2026-12-01", headers=h).status_code == 400
    assert client.get("/api/v1/admin/analytics/funnel?date_from=2026-01-01&date_to=2026-12-31", headers=h).status_code == 400
    assert client.get("/api/v1/admin/analytics/funnel?window_days=0", headers=h).status_code == 400
    assert client.get("/api/v1/admin/analytics/funnel?source=spoof", headers=h).status_code == 400
    # 管理端限流
    main_mod._RATE_HITS.clear()
    monkeypatch.setitem(main_mod._RATE_LIMITS, "admin", (2, 60.0))
    assert client.get("/api/v1/admin/analytics/summary", headers=h).status_code == 200
    assert client.get("/api/v1/admin/analytics/summary", headers=h).status_code == 200
    assert client.get("/api/v1/admin/analytics/summary", headers=h).status_code == 429


def test_cors_preflight_for_events_headers(client):
    r = client.options(
        "/api/v1/events",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-cg-anon-id,x-cg-session-id,authorization",
        },
    )
    assert r.status_code in {200, 204}
    allow_headers = (r.headers.get("access-control-allow-headers") or "").lower()
    for header in ("content-type", "x-cg-anon-id", "x-cg-session-id", "authorization"):
        assert header in allow_headers
    # DELETE 任务预检允许
    r = client.options(
        "/api/v1/jobs/abc",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert r.status_code in {200, 204}
    assert "DELETE" in (r.headers.get("access-control-allow-methods") or "")


def test_config_range_validation(settings_env, monkeypatch):
    from app.config import _analytics_config_problems

    assert _analytics_config_problems(settings_env) == []
    settings_env.analytics_min_cohort_size = 5
    settings_env.events_max_body_bytes = 100  # 越界
    problems = _analytics_config_problems(settings_env)
    assert any("EVENTS_MAX_BODY_BYTES" in p for p in problems)


def test_event_error_isolation(client, settings_env, monkeypatch):
    """埋点写入异常不得影响主业务（建任务仍成功）。"""
    from app.services import analytics as analytics_service

    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(analytics_service, "store_event_isolated", boom)
    job = _make_job(client)
    assert job["job_id"] and job["track_id"]
    assert calls["n"] >= 1


# ── QA 回归（D1/D2/D3/D4/D5/D6/D7/D8/D12/D13/D14/D15） ──


def test_qa_srv_prefix_top_level_props_and_unknown_bad_props(client):
    # D3 客户端不得占用 srv: 前缀
    r = _events(client, {"name": "visit", "event_id": "srv:unlock:abcdef0123456789abcdef0123456789"})
    assert r.status_code == 400
    assert _db_rows() == []
    # D4 旧客户端顶层 props 白名单合并；显式 props 优先
    r = _events(client, {
        "name": "upload",
        "path": "/upload",
        "file_type": "pdf",
        "size_kb": 12,
        "mock": True,
        "filename": "secret.pdf",
        "props": {"scenario": "rental", "file_type": "docx"},
    })
    assert r.status_code == 202
    row = _db_rows()[-1]
    assert row.name == "upload_start"
    assert row.props == {"scenario": "rental", "file_type": "docx", "size_kb": 12, "mock": True}
    assert "filename" not in row.props
    # D12 未知事件 + 非法 props 固定 202 ignored，不落库
    r = _events(client, {"name": "never_seen", "props": {"a": {"b": 1}}})
    assert r.status_code == 202 and r.json().get("ignored") is True
    assert len(_db_rows()) == 1


def test_qa_rate_limit_retry_after(client, monkeypatch):
    from app import main as main_mod

    monkeypatch.setitem(main_mod._RATE_LIMITS, "events", (1, 60.0))
    assert _events(client, {"name": "visit"}).status_code == 202
    r = _events(client, {"name": "visit"})
    assert r.status_code == 429
    assert int(r.headers.get("retry-after", "0")) >= 1


def test_qa_funnel_cross_day_window_not_truncated(client, settings_env):
    settings_env.analytics_min_cohort_size = 0
    anon = "anon_crossday_0123456789"
    base = dt.datetime(2026, 12, 10, 23, 0, 0)
    for i, name in enumerate(["visit", "upload_start", "upload_success"]):
        _insert_event(name=name, anon_id=anon, created_at=base + dt.timedelta(minutes=i * 10), event_id=f"evt_cd_{i}")
    _insert_event(name="report_done", anon_id=anon, created_at=dt.datetime(2026, 12, 11, 1, 0, 0), event_id="evt_cd_report")
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-10&date_to=2026-12-10&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    assert r.status_code == 200
    counts = {s["step"]: s["users"] for s in r.json()["steps"]}
    assert counts["report_done"] == 1


def test_qa_k_suppression_no_differencing(client, settings_env):
    for i in range(3):
        _insert_event(name="visit", anon_id=f"anon_small_{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 20, 12, 0, 0), event_id=f"evt_small_{i}")
    for i in range(7):
        _insert_event(name="visit", anon_id=f"anon_big_{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 21, 12, 0, 0), event_id=f"evt_big_{i}")
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-21&daily=1",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    # 整体漏斗保持精确可见（3+7=10），不因某日 3 人小样本置空
    assert data["visit_users"] == 10
    assert data["steps"][0]["users"] == 10
    assert data["steps"][0]["raw_users"] == 10
    # daily 维度含 12-20 的 3 人小 cell -> 整条 daily 维度隐藏，不保留 7 人日做差集反推
    assert data["suppressed"] is True
    assert data["suppressed_dimensions"] == ["daily"]
    assert data["daily"] == []
    assert "suppressed_visit_users" not in data
    assert "suppressed_users" not in data
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    # 总计精确可见；所有分组维度均含 3 人小桶 -> 各维度整维隐藏
    assert s["total_events"] == 3 and s["unique_users"] == 3
    assert s["totals_suppressed"] is False
    assert s["suppressed"] is True
    assert s["by_name"] == {} and s["by_source"] == {} and s["top_utm"] == []
    assert set(s["suppressed_dimensions"]) >= {"by_name", "by_source", "top_utm"}
    assert "suppressed_users" not in s and "suppressed_visit_users" not in s


def test_qa_admin_audit_and_no_store(client):
    _seed_funnel()
    h = {"X-Admin-Token": "test-admin"}
    r = client.get("/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20", headers=h)
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    r = client.get("/api/v1/admin/analytics/funnel?date_from=2026-13-01", headers=h)
    assert r.status_code == 400
    assert r.headers.get("cache-control") == "no-store"
    from app import db
    from app.analytics_audit import AnalyticsAuditLog

    with db.get_session_factory()() as session:
        rows = session.query(AnalyticsAuditLog).all()
        assert any(row.action == "analytics.funnel" for row in rows)
        assert all("test-admin" not in row.params and "test-admin" not in row.actor_hash for row in rows)
        assert all(len(row.actor_hash) == 32 for row in rows)


def test_qa_delete_and_expire_clear_event_job_ref(client, settings_env):
    from app import db
    from app.models import Event, Job
    from app.services.pipeline import cleanup_expired

    job = _make_job(client)
    track_id = job["track_id"]
    assert any(r.job_ref == track_id for r in _db_rows())
    assert client.delete(f"/api/v1/jobs/{job['job_id']}").status_code == 200
    assert all(r.job_ref != track_id for r in _db_rows())

    job2 = _make_job(client)
    track2 = job2["track_id"]
    with db.get_session_factory()() as session:
        row = session.query(Job).filter(Job.id == job2["job_id"]).one()
        row.expires_at = dt.datetime(2020, 1, 1)
        session.commit()
    cleanup_expired(settings_env)
    with db.get_session_factory()() as session:
        assert session.query(Event).filter(Event.job_ref == track2).count() == 0


def test_qa_real_web_flow_headers_and_event_order(client, settings_env):
    """模拟真实 Web：先 await 上报 upload_start，再带 X-CG 匿名头创建任务；漏斗按服务端 created_at 完整。"""
    settings_env.analytics_min_cohort_size = 0
    anon = "anon_" + "a" * 32
    sess = "sess_" + "b" * 24
    assert _events(client, {"name": "visit", "anon_id": anon, "session_id": sess}).status_code == 202
    assert _events(client, {
        "name": "upload_start", "anon_id": anon, "session_id": sess,
        "props": {"file_type": "text/plain", "size_kb": 1},
    }).status_code == 202
    payload = json.dumps({"blocks": [{"page_no": 1, "text": "第一条 租赁期限：一年。\n第二条 押金：5000元不予退还。"}], "filename": "a.txt"})
    created = client.post(
        "/api/v1/jobs",
        data={"text_payload": payload},
        headers={"X-CG-Anon-Id": anon, "X-CG-Session-Id": sess},
    )
    assert created.status_code == 202
    job = created.json()
    assert _events(client, {
        "name": "paywall_view", "anon_id": anon, "session_id": sess, "track_id": job["track_id"],
    }).status_code == 202
    assert client.post(f"/api/v1/jobs/{job['job_id']}/mock-pay").status_code == 200
    # 权威事件 anon_id 来自任务匿名头
    server_rows = [r for r in _db_rows() if r.job_ref == job["track_id"] and r.source != "unknown"]
    assert any(r.name == "upload_success" and r.anon_id == anon for r in server_rows)
    assert any(r.name == "report_done" and r.anon_id == anon for r in server_rows)
    assert any(r.name == "unlock" and r.anon_id == anon for r in server_rows)
    today = dt.datetime.utcnow().date().isoformat()
    r = client.get(
        f"/api/v1/admin/analytics/funnel?date_from={today}&date_to={today}&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    assert r.status_code == 200, r.text
    counts = {s["step"]: s["users"] for s in r.json()["steps"]}
    assert counts == {
        "visit": 1, "upload_start": 1, "upload_success": 1,
        "report_done": 1, "paywall_view": 1, "unlock": 1,
    }


def test_qa_occurred_at_ignored_and_server_clock_controls_funnel(client, settings_env):
    """P1-1：客户端伪造/偏移 occurred_at 不影响漏斗；仅 created_at 决定日期/顺序/window。"""
    from app import db
    from app.models import Event

    settings_env.analytics_min_cohort_size = 0
    anon = "anon_ctrl_0123456789ab"
    t0 = dt.datetime(2026, 12, 20, 12, 0, 0)
    # 客户端故意提供反向/远期 occurred_at
    assert _events(client, {"name": "visit", "anon_id": anon, "occurred_at": "2099-01-01T00:00:00Z"}).status_code == 202
    assert _events(client, {"name": "upload_start", "anon_id": anon, "occurred_at": "2000-01-01T00:00:00Z"}).status_code == 202
    for name in ("upload_success", "report_done", "paywall_view", "unlock"):
        if name == "paywall_view":
            assert _events(client, {"name": name, "anon_id": anon, "occurred_at": "2001-01-01T00:00:00Z"}).status_code == 202
        else:
            _insert_event(name=name, anon_id=anon, created_at=t0, occurred_at=dt.datetime(2001, 1, 1))
    with db.get_session_factory()() as session:
        rows = session.query(Event).filter(Event.anon_id == anon).order_by(Event.id.asc()).all()
        assert len(rows) == 6
        for row in rows:
            # 首访在 12-20 12:00，其余步骤在其后 1 天（窗口内）；occurred_at 反向/远期均不参与计算
            if row.name == "visit":
                row.created_at = t0
            elif row.name == "upload_start":
                row.created_at = t0 + dt.timedelta(hours=1)
            else:
                row.created_at = t0 + dt.timedelta(days=1)
            row.occurred_at = t0 - dt.timedelta(days=100) if row.name == "unlock" else t0 + dt.timedelta(days=100)
        # upload_start 故意放到窗口外 8 天（occurred_at 仍在窗口内，不能参与计算）
        upload = next(r for r in rows if r.name == "upload_start")
        upload.created_at = t0 + dt.timedelta(days=8)
        session.commit()
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    counts = {s["step"]: s["users"] for s in r.json()["steps"]}
    assert counts["visit"] == 1
    assert counts["upload_start"] == 0  # created_at 超出 7 天窗口 -> 不推进（尽管 occurred_at 在窗口内）
    # 恢复 upload_start 到窗口内，漏斗完整；客户端 occurred_at 仍反向/远期也不影响
    with db.get_session_factory()() as session:
        upload = session.query(Event).filter(Event.anon_id == anon, Event.name == "upload_start").one()
        upload.created_at = t0 + dt.timedelta(hours=1)
        session.commit()
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    counts = {s["step"]: s["users"] for s in r.json()["steps"]}
    assert counts == {"visit": 1, "upload_start": 1, "upload_success": 1, "report_done": 1, "paywall_view": 1, "unlock": 1}
    # occurred_at 远期不改变首访日期归属
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2099-01-01&date_to=2099-01-01&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    counts = {s["step"]: s["users"] for s in r.json()["steps"]}
    assert counts["visit"] == 0


def test_qa_chunked_body_without_content_length(client):
    """P1-8 补充：无 Content-Length 的分块流式请求超 16KB 也必须 413 且不完整缓冲。"""

    def gen():
        yield b'{"name":"visit","padding":"'
        for _ in range(5):
            yield b"a" * 4096
        yield b'"}'

    r = client.post("/api/v1/events", content=gen(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_qa_audit_failure_fails_closed_and_hash_length(client, monkeypatch):
    from app import analytics_routes
    from app.analytics_audit import actor_hash

    assert len(actor_hash("test-admin")) == 32
    monkeypatch.setattr(analytics_routes, "record_admin_query", lambda *a, **k: False)
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    assert r.status_code == 503


def test_qa_summary_k_suppression_no_exact_small_counts(client, settings_env):
    # 小来源 3 人 + 大来源 7 人：by_source 整维隐藏，总计/整体仍精确可见
    for i in range(3):
        _insert_event(name="visit", anon_id=f"anon_ss_{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 20, 12, 0, 0), event_id=f"evt_ss_{i}", source="miniprogram")
    for i in range(7):
        _insert_event(name="visit", anon_id=f"anon_sb_{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 20, 13, 0, 0), event_id=f"evt_sb_{i}", source="web")
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 10 and s["unique_users"] == 10
    assert s["totals_suppressed"] is False and s["joint_suppression"] is False
    assert s["suppressed"] is True
    assert s["suppressed_dimensions"] == ["by_source"]
    # 整条 by_source 维度隐藏：大桶 web 也不保留，避免 10-7 反推 3 人
    assert s["by_source"] == {}
    assert s["suppressed_cells"] == 2  # 仅隐藏 cell 数量
    # 其他维度无小样本，正常显示
    assert s["by_name"]["visit"]["users"] == 10 and s["by_name"]["visit"]["events"] == 10
    assert len(s["top_utm"]) == 1 and s["top_utm"][0]["users"] == 10
    assert "suppressed_users" not in s
    assert "suppressed_visit_users" not in s


def test_qa_summary_all_utm_buckets_no_topn_truncation_leak(client, settings_env):
    # 10 个 5 人大 UTM 桶 + 第 11 个 2 人小尾部桶：
    # 全部桶（含尾部）都参与判断，尾部小样本使 top_utm 整维隐藏，总计仍精确可见。
    base = dt.datetime(2026, 12, 20, 9, 0, 0)
    seq = 0
    for b in range(10):
        for u in range(5):
            _insert_event(
                name="visit",
                anon_id=f"anon_ut{b:02d}_{u:02d}_0123456789",
                created_at=base + dt.timedelta(seconds=seq),
                event_id=f"evt_ut_{b}_{u}",
                source="web",
                utm_source=f"src{b:02d}",
            )
            seq += 1
    for u in range(2):
        _insert_event(
            name="visit",
            anon_id=f"anon_ut_tail_{u}_0123456789",
            created_at=base + dt.timedelta(seconds=seq),
            event_id=f"evt_ut_tail_{u}",
            source="web",
            utm_source="tail-small",
        )
        seq += 1
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 52 and s["unique_users"] == 52
    assert s["totals_suppressed"] is False
    assert s["suppressed"] is True
    assert "top_utm" in s["suppressed_dimensions"] and "by_utm" in s["suppressed_dimensions"]
    assert s["top_utm"] == []  # 整条 UTM 维度隐藏，不泄露尾部 2 人或任何大桶
    assert s["suppressed_cells"] == 11  # 隐藏 cell 数量，非人数
    # 其他维度无小样本正常显示
    assert s["by_name"]["visit"]["users"] == 52
    assert s["by_source"]["web"]["users"] == 52
    # K=0 时不做抑制且返回全部 11 个桶（含尾部 2 人），不截断
    saved_k = settings_env.analytics_min_cohort_size
    settings_env.analytics_min_cohort_size = 0
    try:
        r0 = client.get(
            "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
            headers={"X-Admin-Token": "test-admin"},
        )
        s0 = r0.json()
        assert len(s0["top_utm"]) == 11
        assert s0["suppressed"] is False and s0["suppressed_dimensions"] == []
        assert s0["total_events"] == 52
        assert any(b["utm_source"] == "tail-small" and b["users"] == 2 for b in s0["top_utm"])
    finally:
        settings_env.analytics_min_cohort_size = saved_k


def test_qa_summary_joint_suppression_blocks_cross_dimension_difference(client, settings_env):
    # 7 个 web + 3 个 miniprogram：by_source 整维隐藏；by_name/top_utm 无小桶正常；总计精确可见
    for i in range(7):
        _insert_event(name="visit", anon_id=f"anon_cd_w{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 20, 10, 0, 0), event_id=f"evt_cd_w{i}", source="web")
    for i in range(3):
        _insert_event(name="visit", anon_id=f"anon_cd_m{i:02d}_0123456789", created_at=dt.datetime(2026, 12, 20, 11, 0, 0), event_id=f"evt_cd_m{i}", source="miniprogram")
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 10 and s["unique_users"] == 10
    assert s["totals_suppressed"] is False and s["joint_suppression"] is False
    assert s["suppressed"] is True and s["suppressed_dimensions"] == ["by_source"]
    assert s["by_source"] == {}
    assert s["by_name"]["visit"]["users"] == 10
    assert s["top_utm"][0]["users"] == 10


def test_qa_summary_joint_suppression_cross_dim_without_small_bucket(client, settings_env):
    # 所有单维度桶都 >= K：所有维度正常显示，不因跨维度差集（10-7=3）置空总计
    seq = []
    for i in range(5):
        seq.append(("visit", f"anon_xo_v{i}_0123456789", "other", "evt_xo_v" + str(i)))
        seq.append(("report", f"anon_xo_v{i}_0123456789", "other", "evt_xo_r" + str(i)))
        seq.append(("visit", f"anon_xw_v{i}_0123456789", "web", "evt_xw_v" + str(i)))
        seq.append(("report", f"anon_xw_v{i}_0123456789", "web", "evt_xw_r" + str(i)))
    for i in range(2):
        seq.append(("visit", f"anon_xw_o{i}_0123456789", "web", "evt_xw_ov" + str(i)))
    for idx, (name, anon, source, event_id) in enumerate(seq):
        _insert_event(name=name, anon_id=anon, created_at=dt.datetime(2026, 12, 20, 12, 0, idx), event_id=event_id, source=source)
    single = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20&utm_source=zzz",
        headers={"X-Admin-Token": "test-admin"},
    ).json()
    assert single["total_events"] == 0  # 过滤后无数据，不触发抑制（K=5 下 0 允许）
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 22 and s["unique_users"] == 12
    assert s["totals_suppressed"] is False
    assert s["suppressed"] is False and s["suppressed_dimensions"] == []
    assert s["by_name"]["visit"]["users"] == 12 and s["by_name"]["report"]["users"] == 10
    assert s["by_source"]["web"]["users"] == 7 and s["by_source"]["other"]["users"] == 5
    assert len(s["top_utm"]) == 1 and s["top_utm"][0]["users"] == 12


# ── PM 最终 K=5 口径回归（只收窄分组/分桶 cell，总计/整体漏斗始终精确） ──


def test_pm_k5_large_cohort_overall_funnel_and_summary_totals_visible(client, settings_env):
    # 100 visit / 99 upload_start~paywall_view / 2 unlock：整体漏斗与 summary 总计必须精确可见
    base = dt.datetime(2026, 12, 20, 8, 0, 0)
    for i in range(100):
        _insert_event(name="visit", anon_id=f"anon_pm_{i:03d}_0123456789", created_at=base + dt.timedelta(seconds=i), event_id=f"evt_pm_visit_{i:03d}", source="web")
    for i in range(99):
        for j, name in enumerate(["upload_start", "upload_success", "report_done", "paywall_view"]):
            _insert_event(
                name=name,
                anon_id=f"anon_pm_{i:03d}_0123456789",
                created_at=base + dt.timedelta(hours=1, seconds=i * 10 + j),
                event_id=f"evt_pm_{name}_{i:03d}",
                source="web",
            )
    for i in range(2):
        _insert_event(
            name="unlock",
            anon_id=f"anon_pm_{i:03d}_0123456789",
            created_at=base + dt.timedelta(hours=2, seconds=i),
            event_id=f"evt_pm_unlock_{i:03d}",
            source="web",
        )
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&window_days=7",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    assert data["visit_users"] == 100
    counts = {s["step"]: s["users"] for s in data["steps"]}
    assert counts == {
        "visit": 100, "upload_start": 99, "upload_success": 99,
        "report_done": 99, "paywall_view": 99, "unlock": 2,
    }
    assert data["suppressed"] is False  # 未请求 daily，无分组维度
    for step in data["steps"]:
        assert step["users"] is not None and step["conversion_from_visit"] is not None
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 100 + 99 * 4 + 2
    assert s["unique_users"] == 100
    assert s["totals_suppressed"] is False
    assert s["by_source"]["web"]["users"] == 100
    assert len(s["top_utm"]) == 1 and s["top_utm"][0]["users"] == 100
    # by_name 含 unlock=2 小桶 -> 该维度整维隐藏，但总计/其他维度仍可见
    assert s["by_name"] == {}
    assert s["suppressed"] is True and s["suppressed_dimensions"] == ["by_name"]
    assert "suppressed_users" not in s and "suppressed_visit_users" not in s


def test_pm_k5_no_anon_and_unattributed_events_do_not_suppress_totals(client, settings_env):
    # 3 条无 anon 事件：不得因小样本/无 anon 触发整体置空
    for i in range(3):
        _insert_event(name="visit", anon_id=None, created_at=dt.datetime(2026, 12, 20, 9, 0, i), event_id=f"evt_pm_noanon_{i}", source="web")
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    assert data["visit_users"] == 0
    assert all(step["users"] == 0 for step in data["steps"])
    assert data["suppressed"] is False
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 3 and s["unique_users"] == 0
    assert s["totals_suppressed"] is False and s["suppressed"] is False
    assert s["by_name"]["visit"]["events"] == 3 and s["by_name"]["visit"]["users"] == 0
    assert s["by_source"]["web"]["events"] == 3 and s["by_source"]["web"]["users"] == 0
    assert len(s["top_utm"]) == 1 and s["top_utm"][0]["users"] == 0
    # 再加 3 条未归因（source=unknown、无 UTM）但有 anon 的事件：
    # 总计仍精确可见；unknown cell 3 人 <K 计为该维度小样本 -> 仅 by_source 整维隐藏
    for i in range(3):
        _insert_event(name="visit", anon_id=f"anon_pm_unk_{i}_0123456789", created_at=dt.datetime(2026, 12, 20, 10, 0, i), event_id=f"evt_pm_unk_{i}", source="unknown")
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    assert data["visit_users"] == 3 and data["steps"][0]["users"] == 3
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 6 and s["unique_users"] == 3
    assert s["totals_suppressed"] is False
    assert s["suppressed"] is True
    assert set(s["suppressed_dimensions"]) >= {"by_name", "by_source", "top_utm"}
    assert s["by_source"] == {}
    assert s["by_name"] == {} and s["top_utm"] == []


def test_pm_k5_by_source_small_cell_hides_whole_dimension_keeps_overall(client, settings_env):
    base = dt.datetime(2026, 12, 20, 12, 0, 0)
    for i in range(3):
        _insert_event(name="visit", anon_id=f"anon_pm_srcm_{i}_0123456789", created_at=base + dt.timedelta(seconds=i), event_id=f"evt_pm_srcm_{i}", source="miniprogram")
    for i in range(7):
        _insert_event(name="visit", anon_id=f"anon_pm_srcw_{i}_0123456789", created_at=base + dt.timedelta(seconds=10 + i), event_id=f"evt_pm_srcw_{i}", source="web")
    for i in range(7):
        _insert_event(name="upload_start", anon_id=f"anon_pm_srcw_{i}_0123456789", created_at=base + dt.timedelta(minutes=1, seconds=i), event_id=f"evt_pm_srcw_up_{i}", source="web")
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    assert data["visit_users"] == 10
    counts = {s["step"]: s["users"] for s in data["steps"]}
    assert counts["visit"] == 10 and counts["upload_start"] == 7
    assert data["suppressed"] is False
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 17 and s["unique_users"] == 10
    assert s["totals_suppressed"] is False
    assert s["suppressed"] is True
    assert "by_source" in s["suppressed_dimensions"]
    assert s["by_source"] == {}  # 大桶 web 也一并隐藏，不留下 10-7=3 残差
    assert s["by_name"]["visit"]["users"] == 10 and s["by_name"]["upload_start"]["users"] == 7
    assert len(s["top_utm"]) == 1 and s["top_utm"][0]["users"] == 10


def test_pm_k5_no_small_cells_returns_all_dimensions_without_truncation(client, settings_env):
    # 11 个 UTM 桶，每桶 5 人（均 >=K）：所有维度正常显示，top_utm 全部 11 桶不截断
    base = dt.datetime(2026, 12, 20, 9, 0, 0)
    seq = 0
    for b in range(11):
        for u in range(5):
            _insert_event(
                name="visit",
                anon_id=f"anon_pm_b{b:02d}_{u:02d}_0123456789",
                created_at=base + dt.timedelta(seconds=seq),
                event_id=f"evt_pm_b{b:02d}_{u}",
                source="web",
                utm_source=f"net{b:02d}",
            )
            seq += 1
    r = client.get(
        "/api/v1/admin/analytics/summary?date_from=2026-12-20&date_to=2026-12-20",
        headers={"X-Admin-Token": "test-admin"},
    )
    s = r.json()
    assert s["total_events"] == 55 and s["unique_users"] == 55
    assert s["totals_suppressed"] is False and s["suppressed"] is False
    assert s["suppressed_dimensions"] == [] and s["suppressed_cells"] == 0
    assert len(s["top_utm"]) == 11
    assert all(row["users"] == 5 and row["events"] == 5 and row["suppressed"] is False for row in s["top_utm"])
    assert {row["utm_source"] for row in s["top_utm"]} == {f"net{b:02d}" for b in range(11)}
    assert s["by_name"]["visit"]["users"] == 55
    assert s["by_source"]["web"]["users"] == 55
    r = client.get(
        "/api/v1/admin/analytics/funnel?date_from=2026-12-20&date_to=2026-12-20&daily=1",
        headers={"X-Admin-Token": "test-admin"},
    )
    data = r.json()
    assert data["visit_users"] == 55 and data["suppressed"] is False
    assert len(data["daily"]) == 1 and data["daily"][0]["visit_users"] == 55
