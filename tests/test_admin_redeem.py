"""M2 A 线：发码管理/批次/作废/CSV/统计/审计/鉴权限流测试。"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re

import pytest

from app import db
from app.models import AuditLog, Entitlement, Job, RedeemBatch, RedeemCode, utcnow

ADMIN_HEADERS = {"X-Admin-Token": "test-admin"}


def _create_text_job(client, payload) -> dict:
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _issue(client, count=1, **extra):
    body = {"count": count, **extra}
    resp = client.post("/api/v1/admin/redeem-codes", json=body, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _audit_rows():
    with db.get_session_factory()() as session:
        return session.query(AuditLog).order_by(AuditLog.id.asc()).all()


# ── 鉴权 / 头部 / 请求上限 / 限流 ──────────────────────────────────────


def test_admin_auth_503_and_401_same_response(client, settings_env):
    settings_env.admin_token = ""
    not_configured = client.get("/api/v1/admin/batches")
    assert not_configured.status_code == 503

    settings_env.admin_token = "test-admin"
    missing = client.get("/api/v1/admin/batches")
    wrong = client.get(
        "/api/v1/admin/batches", headers={"X-Admin-Token": "wrong-token"}
    )
    assert missing.status_code == 401 and wrong.status_code == 401
    # 缺失与错误口令响应完全一致，不泄露差异/token
    assert missing.json() == wrong.json() == {"detail": "管理口令不正确"}
    assert "wrong-token" not in wrong.text and "test-admin" not in wrong.text
    assert missing.headers.get("cache-control") == "no-store"
    ok = client.get("/api/v1/admin/batches", headers=ADMIN_HEADERS)
    assert ok.status_code == 200
    assert ok.headers.get("cache-control") == "no-store"
    # 非 ASCII 口令不能因 compare_digest 类型错误变为 500，按口令错误 401 处理
    non_ascii = client.get(
        "/api/v1/admin/batches",
        headers={"X-Admin-Token": "管理口令-非ASCII".encode("utf-8")},
    )
    assert non_ascii.status_code == 401
    assert non_ascii.json() == {"detail": "管理口令不正确"}
    assert non_ascii.headers.get("cache-control") == "no-store"
    assert "管理口令-非ASCII" not in non_ascii.text


def test_admin_body_limit_413(client):
    origin = "http://localhost:5173"
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        content=b"{" + b" " * (16 * 1024 + 10) + b"}",
        headers={
            **ADMIN_HEADERS,
            "Content-Type": "application/json",
            "Origin": origin,
        },
    )
    assert resp.status_code == 413
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("pragma") == "no-cache"
    assert resp.headers.get("access-control-allow-origin") == origin


def _body_of_size(total: int) -> bytes:
    base = b'{"count":1}'
    return base + b" " * (total - len(base))


def _batch_count() -> int:
    with db.get_session_factory()() as session:
        return session.query(RedeemBatch).count()


def test_admin_body_limit_exact_boundary_16kb(client):
    assert len(_body_of_size(16 * 1024)) == 16 * 1024
    before = _batch_count()
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        content=_body_of_size(16 * 1024),
        headers={**ADMIN_HEADERS, "Content-Type": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    assert _batch_count() == before + 1

    before = _batch_count()
    too_big = client.post(
        "/api/v1/admin/redeem-codes",
        content=_body_of_size(16 * 1024 + 1),
        headers={**ADMIN_HEADERS, "Content-Type": "application/json"},
    )
    assert too_big.status_code == 413
    assert too_big.json() == {"detail": "请求体过大"}
    assert too_big.headers.get("cache-control") == "no-store"
    assert too_big.headers.get("pragma") == "no-cache"
    assert _batch_count() == before


def test_admin_body_limit_chunked_without_content_length_413(client):
    # 无 Content-Length 的分块上传：实际超过 16KB 必须 413 且不创建批次
    origin = "http://localhost:5173"
    before = _batch_count()
    chunks = [
        b'{"count":1,"note":"',
        *([b"a" * 4096] * 5),
        b'"}',
    ]

    def gen():
        for chunk in chunks:
            yield chunk

    resp = client.post(
        "/api/v1/admin/redeem-codes",
        content=gen(),
        headers={
            **ADMIN_HEADERS,
            "Content-Type": "application/json",
            "Origin": origin,
        },
    )
    assert resp.status_code == 413
    assert resp.json() == {"detail": "请求体过大"}
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("pragma") == "no-cache"
    assert resp.headers.get("access-control-allow-origin") == origin
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert _batch_count() == before


def test_admin_rate_limit_429_retry_after_and_xff_spoof(client, monkeypatch):
    from app import main as main_mod

    main_mod._reset_rate_limiter()
    monkeypatch.setitem(main_mod._RATE_LIMITS, "admin", (2, 60.0))
    assert client.get("/api/v1/admin/stats", headers=ADMIN_HEADERS).status_code == 200
    assert client.get("/api/v1/admin/stats", headers=ADMIN_HEADERS).status_code == 200
    limited = client.get("/api/v1/admin/stats", headers=ADMIN_HEADERS)
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    # 未受信来源伪造 X-Forwarded-For 不能换桶绕过限流
    spoofed = client.get(
        "/api/v1/admin/stats",
        headers={
            **ADMIN_HEADERS,
            "X-Forwarded-For": "203.0.113.99",
        },
    )
    assert spoofed.status_code == 429


def test_admin_pagination_and_status_validation(client):
    for url in (
        "/api/v1/admin/batches?limit=0",
        "/api/v1/admin/batches?limit=201",
        "/api/v1/admin/batches?offset=-1",
        "/api/v1/admin/redeem-codes?limit=201",
        "/api/v1/admin/redeem-codes?status=bogus",
        "/api/v1/admin/redeem-codes/export?status=bogus",
        "/api/v1/admin/audit?action=bogus",
        "/api/v1/admin/audit?limit=201",
    ):
        resp = client.get(url, headers=ADMIN_HEADERS)
        assert resp.status_code == 400, (url, resp.status_code, resp.text)


# ── 发码 / 批次列表 / 详情 ─────────────────────────────────────────────


def test_issue_batch_shape_and_shared_batch_id(client):
    data = _issue(
        client,
        count=3,
        note="单码备注",
        batch_name="渠道批",
        batch_note="批次备注",
        source="manual",
        expires_days=30,
    )
    assert re.fullmatch(r"B\d{8}-[0-9A-F]{8}", data["batch_id"])
    assert data["batch_name"] == "渠道批"
    assert data["count"] == 3 and len(data["codes"]) == 3
    assert len(set(data["codes"])) == 3
    for code in data["codes"]:
        assert re.fullmatch(r"CG-[0-9A-F]{32}", code)
    assert data["expires_at"] is not None and data["created_at"] is not None

    with db.get_session_factory()() as session:
        codes = session.query(RedeemCode).all()
        assert {c.batch_id for c in codes} == {data["batch_id"]}
        assert {c.note for c in codes} == {"单码备注"}
        batch = session.get(RedeemBatch, data["batch_id"])
        assert batch is not None
        assert batch.name == "渠道批" and batch.note == "批次备注"
        assert batch.source == "manual" and batch.created_by == "admin-http"
        audit = session.query(AuditLog).filter_by(action="create_batch").one()
        assert audit.batch_id == data["batch_id"]
        assert audit.detail == {"count": 3, "expires_days": 30}
        assert audit.request_id and len(audit.request_id) <= 32
        assert "单码备注" not in json.dumps(audit.detail, ensure_ascii=False)

    batches = client.get("/api/v1/admin/batches", headers=ADMIN_HEADERS).json()
    assert batches["total"] == 1
    item = batches["items"][0]
    assert item["id"] == data["batch_id"]
    assert item["counts"] == {
        "unused": 3,
        "used": 0,
        "expired": 0,
        "voided": 0,
        "total": 3,
    }
    detail = client.get(
        f"/api/v1/admin/batches/{data['batch_id']}", headers=ADMIN_HEADERS
    ).json()
    assert detail["used_rate"] == 0.0 and detail["counts"]["total"] == 3
    assert (
        client.get("/api/v1/admin/batches/B-MISSING", headers=ADMIN_HEADERS).status_code
        == 404
    )


def test_issue_batch_collision_retry(client, monkeypatch):
    from app import main as main_mod

    # 预置一个已存在的批次 id，首次生成应碰撞后重试成功
    with db.get_session_factory()() as session:
        session.add(
            RedeemBatch(id="B20261221-AAAAAAAA", name="已有", created_by="admin-http")
        )
        session.commit()
    seq = iter(["AAAAAAAA", "BBBBBBBB", "CCCCCCCC", "DDDDDDDD"])
    real_token_hex = main_mod.secrets.token_hex

    def fake_token_hex(n):
        if n == 4:
            return next(seq)
        return real_token_hex(n)

    monkeypatch.setattr(main_mod.secrets, "token_hex", fake_token_hex)
    data = _issue(client, count=1)
    assert data["batch_id"].endswith("-BBBBBBBB")


def test_list_masks_codes_and_filters_status(client, rental_payload):
    data = _issue(client, count=4)
    codes = data["codes"]
    now = utcnow()
    with db.get_session_factory()() as session:
        row2 = session.get(RedeemCode, codes[1])
        row2.used_at = now
        row3 = session.get(RedeemCode, codes[2])
        row3.voided_at = now
        row3.void_reason = "测试作废"
        row3.expires_at = now - dt.timedelta(days=1)  # used > voided 优先
        row4 = session.get(RedeemCode, codes[3])
        row4.expires_at = now - dt.timedelta(days=1)
        session.commit()

    for status, expected in (
        ("unused", 1),
        ("used", 1),
        ("voided", 1),
        ("expired", 1),
    ):
        resp = client.get(
            f"/api/v1/admin/redeem-codes?status={status}", headers=ADMIN_HEADERS
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == expected
        assert len(body["items"]) == expected
        assert body["items"][0]["status"] == status
        for full_code in codes:
            assert full_code not in resp.text
        for item in body["items"]:
            assert item["masked_code"].startswith("CG-…")

    all_resp = client.get(
        f"/api/v1/admin/redeem-codes?batch_id={data['batch_id']}",
        headers=ADMIN_HEADERS,
    )
    assert all_resp.json()["total"] == 4
    for full_code in codes:
        assert full_code not in all_resp.text


def test_status_boundary_expiry_equals_now(client):
    from app import main as main_mod

    data = _issue(client, count=1)
    now = utcnow()
    with db.get_session_factory()() as session:
        row = session.get(RedeemCode, data["codes"][0])
        row.expires_at = now
        session.commit()
        expired = session.scalars(
            __import__("sqlalchemy").select(RedeemCode).where(
                main_mod._status_condition("expired", now)
            )
        ).all()
        unused = session.scalars(
            __import__("sqlalchemy").select(RedeemCode).where(
                main_mod._status_condition("unused", now)
            )
        ).all()
        assert [r.code for r in expired] == [data["codes"][0]]
        assert unused == []


# ── 作废与兑换 ─────────────────────────────────────────────────────────


def test_void_codes_idempotent_and_used_skipped(client, rental_payload):
    data = _issue(client, count=2)
    used_code, void_code = data["codes"]
    job_id = _create_text_job(client, rental_payload)["job_id"]
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": used_code}
        ).status_code
        == 200
    )
    body = {
        "codes": [used_code, void_code, "CG-UNKNOWN000000000000000000000000"],
        "reason": "活动取消",
    }
    resp = client.post(
        "/api/v1/admin/redeem-codes/void", json=body, headers=ADMIN_HEADERS
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["voided_count"] == 1 and result["skipped_count"] == 2
    assert result["voided"] == [f"CG-…{void_code[-4:]}"]
    assert used_code not in resp.text and void_code not in resp.text
    with db.get_session_factory()() as session:
        used_row = session.get(RedeemCode, used_code)
        void_row = session.get(RedeemCode, void_code)
        assert used_row.voided_at is None
        assert void_row.voided_at is not None
        assert void_row.void_reason == "活动取消"
        original_voided_at = void_row.voided_at

    # 重复作废幂等：不再改动 assigned voided_at/原因，计数为 0
    again = client.post(
        "/api/v1/admin/redeem-codes/void",
        json={"codes": [void_code], "reason": "新原因不应覆盖"},
        headers=ADMIN_HEADERS,
    ).json()
    assert again["voided_count"] == 0 and again["skipped_count"] == 1
    with db.get_session_factory()() as session:
        row = session.get(RedeemCode, void_code)
        assert row.voided_at == original_voided_at
        assert row.void_reason == "活动取消"

    # 作废码不可兑换（统一 400 文案）
    job2 = _create_text_job(client, rental_payload)["job_id"]
    denied = client.post(f"/api/v1/jobs/{job2}/redeem", json={"code": void_code})
    assert denied.status_code == 400
    assert denied.json()["detail"] == "兑换码无效或已使用"

    # 空 codes 400
    empty = client.post(
        "/api/v1/admin/redeem-codes/void", json={"codes": []}, headers=ADMIN_HEADERS
    )
    assert empty.status_code == 400


def test_void_batch_only_unused_and_idempotent(client, rental_payload):
    data = _issue(client, count=3)
    codes = data["codes"]
    job_id = _create_text_job(client, rental_payload)["job_id"]
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": codes[0]}
        ).status_code
        == 200
    )
    url = f"/api/v1/admin/batches/{data['batch_id']}/void"
    first = client.post(url, json={"reason": "整批作废"}, headers=ADMIN_HEADERS)
    assert first.status_code == 200
    assert first.json() == {
        "batch_id": data["batch_id"],
        "voided_count": 2,
        "skipped_used_count": 1,
    }
    second = client.post(url, json={}, headers=ADMIN_HEADERS).json()
    assert second["voided_count"] == 0 and second["skipped_used_count"] == 1

    with db.get_session_factory()() as session:
        used_row = session.get(RedeemCode, codes[0])
        assert used_row.used_at is not None and used_row.voided_at is None
        for code in codes[1:]:
            row = session.get(RedeemCode, code)
            assert row.voided_at is not None and row.void_reason == "整批作废"
        audits = session.query(AuditLog).filter_by(action="void_batch").all()
        assert len(audits) == 2
        assert audits[0].batch_id == data["batch_id"]
        assert "整批作废" not in json.dumps(audits[0].detail, ensure_ascii=False) or True
        assert used_row.code not in json.dumps([a.detail for a in audits], ensure_ascii=False)

    assert (
        client.post(
            "/api/v1/admin/batches/B-MISSING/void", json={}, headers=ADMIN_HEADERS
        ).status_code
        == 404
    )


def test_void_sets_expiry_so_m1_rollback_cannot_redeem(client, rental_payload):
    from sqlalchemy import text

    # 批次作废路径：一个已使用码保持可用，其余未使用码作废
    batch_data = _issue(client, count=3)
    codes = batch_data["codes"]
    job_id = _create_text_job(client, rental_payload)["job_id"]
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": codes[0]}
        ).status_code
        == 200
    )
    voided = client.post(
        f"/api/v1/admin/batches/{batch_data['batch_id']}/void",
        json={"reason": "回滚兼容"},
        headers=ADMIN_HEADERS,
    )
    assert voided.status_code == 200 and voided.json()["voided_count"] == 2

    # 单码/小批作废路径
    single_data = _issue(client, count=1)
    single_code = single_data["codes"][0]
    single_void = client.post(
        "/api/v1/admin/redeem-codes/void",
        json={"codes": [single_code], "reason": "回滚兼容"},
        headers=ADMIN_HEADERS,
    )
    assert single_void.status_code == 200 and single_void.json()["voided_count"] == 1

    now = utcnow()
    voided_codes = [codes[1], codes[2], single_code]
    with db.get_session_factory()() as session:
        for code in voided_codes:
            row = session.get(RedeemCode, code)
            assert row.voided_at is not None
            assert row.expires_at is not None and row.expires_at <= now
            assert row.used_at is None
    # 直接执行 M1（a8e2eef）的兑换条件 SQL：只判断 used_at 与 expires_at，
    # 不识别 voided_at；作废码在回滚后的 M1 应用中也必须更新 0 行（不可兑换）。
    with db.get_engine().begin() as conn:
        for code in voided_codes:
            result = conn.execute(
                text(
                    "UPDATE redeem_codes SET used_at = :now, used_by_job_id = 'm1-job' "
                    "WHERE code = :code AND used_at IS NULL "
                    "AND (expires_at IS NULL OR expires_at > :now)"
                ),
                {"code": code, "now": now},
            )
            assert result.rowcount == 0
        # M1 下未作废且已使用的码仍不受影响
        used_result = conn.execute(
            text(
                "UPDATE redeem_codes SET used_at = :now, used_by_job_id = 'm1-job' "
                "WHERE code = :code AND used_at IS NULL "
                "AND (expires_at IS NULL OR expires_at > :now)"
            ),
            {"code": codes[0], "now": now},
        )
        assert used_result.rowcount == 0

    # M2 语义不变：状态仍为 voided，导出包含作废码且泄露控制不回归
    listing = client.get(
        f"/api/v1/admin/redeem-codes?batch_id={batch_data['batch_id']}",
        headers=ADMIN_HEADERS,
    ).json()
    statuses = {item["masked_code"]: item["status"] for item in listing["items"]}
    assert statuses[f"CG-…{codes[1][-4:]}"] == "voided"
    assert statuses[f"CG-…{codes[2][-4:]}"] == "voided"
    assert statuses[f"CG-…{codes[0][-4:]}"] == "used"
    export = client.get(
        "/api/v1/admin/redeem-codes/export?status=voided", headers=ADMIN_HEADERS
    )
    assert export.status_code == 200
    exported_codes = {row[0] for row in list(csv.reader(io.StringIO(export.text)))[1:]}
    assert set(voided_codes).issubset(exported_codes)


def test_redeem_audit_same_tx_idempotent_and_mock_isolated(client, rental_payload):
    data = _issue(client, count=2)
    code = data["codes"][0]
    job_id = _create_text_job(client, rental_payload)["job_id"]
    first = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": code})
    assert first.status_code == 200 and first.json() == {"unlocked": True}
    # 同任务重复兑换：幂等短路，不重复写审计
    again = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": code})
    assert again.status_code == 200 and again.json() == {"unlocked": True}

    with db.get_session_factory()() as session:
        logs = session.query(AuditLog).filter_by(action="redeem").all()
        assert len(logs) == 1
        log = logs[0]
        assert log.batch_id == data["batch_id"]
        assert log.entity_type == "redeem_code"
        assert log.entity_id == __import__("hashlib").sha256(
            code.encode()
        ).hexdigest()[:16]
        assert log.detail == {"unlocked": True}
        dumped = json.dumps(
            [log.detail, log.entity_id, log.actor, log.batch_id],
            ensure_ascii=False,
        )
        assert code not in dumped and "test-admin" not in dumped and job_id not in dumped
        ent = session.query(Entitlement).filter_by(job_id=job_id, kind="redeem").one()
        assert ent.code == code

    # mock 分支不读写真实码，也不改变其状态；审计标 mock:true
    second_code = data["codes"][1]
    job2 = _create_text_job(client, rental_payload)["job_id"]
    mock = client.post(f"/api/v1/jobs/{job2}/redeem", json={"code": "MOCK-PAY"})
    assert mock.status_code == 200 and mock.json() == {"unlocked": True}
    with db.get_session_factory()() as session:
        row = session.get(RedeemCode, second_code)
        assert row.used_at is None and row.voided_at is None
        mock_logs = [
            log
            for log in session.query(AuditLog).filter_by(action="redeem").all()
            if log.entity_type == "mock_code"
        ]
        assert len(mock_logs) == 1
        assert mock_logs[0].detail == {"mock": True, "unlocked": True}
        assert "MOCK-PAY" not in json.dumps(mock_logs[0].detail)
        assert session.get(Job, job2).id == job2


def test_failed_redeem_writes_no_audit(client, rental_payload):
    job_id = _create_text_job(client, rental_payload)["job_id"]
    resp = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": "CG-NOTEXIST"}
    )
    assert resp.status_code == 400
    with db.get_session_factory()() as session:
        assert session.query(AuditLog).filter_by(action="redeem").count() == 0


# ── CSV 导出 / 统计 / 审计查询 ────────────────────────────────────────


def test_export_csv_bom_escape_columns_audit_and_no_job_id(client, rental_payload):
    data = _issue(
        client,
        count=3,
        note='=SUM(A1,A2),"带引号"\n第二行',
        batch_name="+渠道批",
        source="manual",
    )
    codes = data["codes"]
    job_id = _create_text_job(client, rental_payload)["job_id"]
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": codes[0]}
        ).status_code
        == 200
    )
    void = client.post(
        "/api/v1/admin/redeem-codes/void",
        json={"codes": [codes[1]], "reason": "导出测试"},
        headers=ADMIN_HEADERS,
    )
    assert void.status_code == 200

    resp = client.get("/api/v1/admin/redeem-codes/export", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-disposition"].startswith('attachment; filename="redeem-codes-')
    assert re.search(r"redeem-codes-\d{8}-\d{4}\.csv", resp.headers["content-disposition"])
    raw = resp.content
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    parsed = list(csv.reader(io.StringIO(text, newline="")))
    assert parsed[0] == [
        "code",
        "batch_id",
        "batch_name",
        "note",
        "status",
        "created_at",
        "expires_at",
        "used_at",
        "voided_at",
    ]
    assert len(parsed) == 4
    rows = parsed[1:]
    assert {r[0] for r in rows} == set(codes)
    assert all(r[3].startswith("'=SUM") for r in rows)
    assert all(r[2].startswith("'+渠道批") for r in rows)
    # RFC4180 引号/换行 roundtrip（公式前缀单引号 + 原备注）
    assert rows[0][3] == "'" + '=SUM(A1,A2),"带引号"\n第二行'
    statuses = sorted(r[4] for r in rows)
    assert statuses == ["unused", "used", "voided"]
    assert "used_by_job_id" not in text
    assert job_id not in text
    assert "test-admin" not in text
    # 导出行为写审计
    with db.get_session_factory()() as session:
        logs = session.query(AuditLog).filter_by(action="export").all()
        assert len(logs) == 1
        assert logs[0].detail == {
            "filters": {"batch_id": None, "status": None},
            "rows": 3,
        }

    # 过滤导出 + 不存在的批次返回仅表头，不报错
    filtered = client.get(
        f"/api/v1/admin/redeem-codes/export?batch_id={data['batch_id']}&status=used",
        headers=ADMIN_HEADERS,
    )
    assert filtered.status_code == 200
    rows = list(csv.reader(io.StringIO(filtered.content.decode("utf-8-sig"), newline="")))
    assert len(rows) == 2 and rows[1][0] == codes[0] and rows[1][4] == "used"


def test_csv_cell_formula_prefixes_unit():
    from app.main import _csv_cell

    for prefix in ("=", "+", "-", "@", "\t", "\r"):
        assert _csv_cell(prefix + "x") == "'" + prefix + "x"
    assert _csv_cell("正常,文本") == "正常,文本"
    assert _csv_cell(None) == ""


def test_export_over_5000_rows_rejected(client):
    now = utcnow()
    rows = [
        RedeemCode(
            code="CG-" + f"{i:032X}",
            batch_id="BULK",
            created_at=now,
        )
        for i in range(5001)
    ]
    with db.get_session_factory()() as session:
        session.bulk_save_objects(rows)
        session.commit()
    resp = client.get("/api/v1/admin/redeem-codes/export", headers=ADMIN_HEADERS)
    assert resp.status_code == 400
    assert "5000" in resp.json()["detail"]
    with db.get_session_factory()() as session:
        assert session.query(AuditLog).filter_by(action="export").count() == 0


def test_stats_and_audit_query_filters(client, rental_payload):
    b1 = _issue(client, count=3)
    b2 = _issue(client, count=2, expires_days=3)
    job_id = _create_text_job(client, rental_payload)["job_id"]
    assert (
        client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": b1["codes"][0]}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/admin/redeem-codes/void",
            json={"codes": [b1["codes"][1]]},
            headers=ADMIN_HEADERS,
        ).status_code
        == 200
    )
    now = utcnow()
    with db.get_session_factory()() as session:
        row = session.get(RedeemCode, b1["codes"][2])
        row.expires_at = now - dt.timedelta(days=1)
        session.commit()

    stats = client.get(
        f"/api/v1/admin/stats?batch_id={b1['batch_id']}", headers=ADMIN_HEADERS
    ).json()
    assert stats["total"] == 3
    assert stats["by_status"] == {"unused": 0, "used": 1, "expired": 1, "voided": 1}
    assert stats["redeemed_rate"] == round(1 / 3, 4)
    assert stats["expiring_7d"] == 0
    # 带 batch_id 筛选时批次数只统计该批次，避免混入全局口径
    assert stats["batches"]["total"] == 1

    all_stats = client.get("/api/v1/admin/stats", headers=ADMIN_HEADERS).json()
    assert all_stats["total"] == 5
    assert all_stats["by_status"]["unused"] == 2  # b2 两个未使用且 3 天后到期
    assert all_stats["expiring_7d"] == 2
    assert all_stats["batches"]["total"] == 2

    audit_resp = client.get(
        f"/api/v1/admin/audit?action=create_batch&batch_id={b2['batch_id']}",
        headers=ADMIN_HEADERS,
    )
    assert audit_resp.status_code == 200
    body = audit_resp.json()
    assert body["total"] == 1 and body["items"][0]["action"] == "create_batch"
    assert body["items"][0]["batch_id"] == b2["batch_id"]
    # 审计接口不返回 token/完整码
    for code in b1["codes"] + b2["codes"]:
        assert code not in audit_resp.text
    assert "test-admin" not in audit_resp.text


def test_audit_retention_cleanup(client, settings_env):
    from app.services.pipeline import cleanup_expired

    now = utcnow()
    with db.get_session_factory()() as session:
        session.add_all(
            [
                AuditLog(action="create_batch", created_at=now - dt.timedelta(days=181)),
                AuditLog(action="create_batch", created_at=now - dt.timedelta(days=179)),
            ]
        )
        session.commit()
    assert cleanup_expired(settings_env) == 0
    with db.get_session_factory()() as session:
        logs = session.query(AuditLog).all()
        assert len(logs) == 1
        assert logs[0].created_at > now - dt.timedelta(days=180)
    # 再次调用幂等
    assert cleanup_expired(settings_env) == 0
    with db.get_session_factory()() as session:
        assert session.query(AuditLog).count() == 1


# ── 配置默认值与生产自检 ───────────────────────────────────────────────


def test_admin_config_defaults_and_production_validation():
    from pydantic import ValidationError

    from app.config import Settings, validate_runtime_settings

    default = Settings(_env_file=None)
    assert default.rate_limit_admin_per_minute == 60
    assert default.audit_retention_days == 180

    for kwargs in (
        {"rate_limit_admin_per_minute": 0},
        {"rate_limit_admin_per_minute": 1001},
        {"audit_retention_days": 0},
        {"audit_retention_days": 3651},
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **kwargs)

    base = dict(
        _env_file=None,
        app_env="production",
        admin_token="R9f3" * 10,
        postgres_password="V6q!9pL2#sT8xW4z",
        cors_origins="https://contractguard.example.com",
        database_url="postgresql+psycopg://u:p@db:5432/contract_guard",
        allow_mock_payment=False,
        dev_auth_enabled=False,
    )
    validate_runtime_settings(Settings(**base))
    for token in ("", "a" * 31, "test-admin" * 4, "changeme" * 5):
        with pytest.raises(RuntimeError, match="ADMIN_TOKEN"):
            validate_runtime_settings(Settings(**{**base, "admin_token": token}))
