"""API 端到端测试：健康检查、配对、微信登录、任务流程、解锁、删除、埋点、清理。"""

from __future__ import annotations

import json
import os
import tempfile

import pytest


def _create_text_job(client, payload) -> dict:
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _job_headers(created: dict) -> dict:
    return {"X-Job-Token": created["access_token"]}


def test_health(client):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_text_job_flow_locked_then_redeem_and_export(client, settings_env, rental_payload):
    created = _create_text_job(client, rental_payload)
    assert created["status"] == "queued"
    job_id = created["job_id"]
    headers = _job_headers(created)

    # BackgroundTasks 在 TestClient 中同步执行完毕
    resp = client.get(f"/api/v1/jobs/{job_id}", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "done", data
    assert data["error"] is None
    report = data["report"]
    assert report["unlocked"] is False
    assert report["summary"]["total_risks"] >= 4
    assert report["summary"]["high"] >= 3

    risks = report["risks"]
    assert len(risks) == report["summary"]["total_risks"]
    full = [r for r in risks if not r["locked"]]
    locked = [r for r in risks if r["locked"]]
    # 未解锁：仅 1 条高风险全文，其余脱敏
    assert len(full) == 1
    assert full[0]["level"] == "high"
    assert full[0]["quote"]
    assert full[0]["reason"] and full[0]["fix"]
    assert len(locked) == len(risks) - 1
    for r in locked:
        assert r["quote"] == "" and r["reason"] == "" and r["fix"] == ""
        assert r["title"]

    # 报告存在于数据库，payload 已清空
    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        assert job.payload is None
        assert job.engine_mode == "rule-only"
        assert job.expires_at is not None
        assert job.page_count == 2
        assert job.scenario == "租房"

    # 未解锁时导出不泄露锁定条目原文
    md_resp = client.get(f"/api/v1/jobs/{job_id}/export", headers=headers)
    assert md_resp.status_code == 200
    md = md_resp.text
    assert "付费解锁后查看原文" in md
    assert "押金不予退还" not in md

    # 管理端生成兑换码
    admin = client.post(
        "/api/v1/admin/redeem-codes",
        json={"count": 2, "note": "测试批次"},
        headers={"X-Admin-Token": "test-admin"},
    )
    assert admin.status_code == 200
    codes = admin.json()["codes"]
    assert len(codes) == 2 and len(set(codes)) == 2

    # 无管理口令被拒
    denied = client.post("/api/v1/admin/redeem-codes", json={"count": 1})
    assert denied.status_code == 401

    # 兑换码解锁
    red = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": codes[0]}, headers=headers
    )
    assert red.status_code == 200 and red.json() == {"unlocked": True}

    # 重复兑换同一任务保持解锁；兑换码不能用于其他任务
    red_again = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": codes[0]}, headers=headers
    )
    assert red_again.json() == {"unlocked": True}

    second = _create_text_job(client, rental_payload)
    used = client.post(
        f"/api/v1/jobs/{second['job_id']}/redeem",
        json={"code": codes[0]},
        headers=_job_headers(second),
    )
    assert used.status_code == 400

    # 解锁后全文可见
    unlocked = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["report"]
    assert unlocked["unlocked"] is True
    assert all(not r["locked"] for r in unlocked["risks"])
    assert all(r["quote"] and r["reason"] and r["fix"] for r in unlocked["risks"])
    assert "押金不予退还" in client.get(f"/api/v1/jobs/{job_id}/export", headers=headers).text

    # 无效兑换码
    bad = client.post(
        f"/api/v1/jobs/{second['job_id']}/redeem",
        json={"code": "NOPE-0000"},
        headers=_job_headers(second),
    )
    assert bad.status_code == 400


def test_mock_pay_unlocks(client, rental_payload):
    created = _create_text_job(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    resp = client.post(f"/api/v1/jobs/{job_id}/mock-pay", headers=headers)
    assert resp.status_code == 200 and resp.json() == {"unlocked": True}
    report = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["report"]
    assert report["unlocked"] is True


def test_delete_job_removes_rows(client, settings_env, rental_payload):
    created = _create_text_job(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    resp = client.delete(f"/api/v1/jobs/{job_id}", headers=headers)
    assert resp.status_code == 200 and resp.json() == {"deleted": True}
    assert client.get(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 404
    assert client.delete(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 404


def test_pair_code_and_pair(client):
    # 首次生成配对码返回匿名 web token
    pc = client.post("/api/v1/auth/pair-code")
    assert pc.status_code == 200
    body = pc.json()
    assert body["code"] and body["token"] and body["user_id"]

    # 扩展用配对码换 token
    paired = client.post("/api/v1/auth/pair", json={"code": body["code"]})
    assert paired.status_code == 200
    pair_body = paired.json()
    assert pair_body["token"] and pair_body["user_id"] == body["user_id"]

    # 一次性：重复使用失败
    again = client.post("/api/v1/auth/pair", json={"code": body["code"]})
    assert again.status_code == 400
    missing = client.post("/api/v1/auth/pair", json={"code": "NOPE1234"})
    assert missing.status_code == 404

    # 已带 web token 再生成配对码：返回本用户新的有效 token（兼容 Web 端二次点击），沿用同一用户
    pc2 = client.post(
        "/api/v1/auth/pair-code", headers={"Authorization": f"Bearer {body['token']}"}
    ).json()
    assert pc2["token"] and pc2["user_id"] == body["user_id"]
    paired2 = client.post("/api/v1/auth/pair", json={"code": pc2["code"]}).json()
    assert paired2["user_id"] == body["user_id"]
    # 新旧 web token 均有效
    for tok in (body["token"], pc2["token"]):
        again_pc = client.post(
            "/api/v1/auth/pair-code", headers={"Authorization": f"Bearer {tok}"}
        )
        assert again_pc.status_code == 200
        assert again_pc.json()["user_id"] == body["user_id"]


def test_pair_code_expires(client):
    from app import db
    from app.models import PairingCode, utcnow
    import datetime as dt

    body = client.post("/api/v1/auth/pair-code").json()
    with db.get_session_factory()() as session:
        row = session.get(PairingCode, body["code"])
        row.expires_at = utcnow() - dt.timedelta(seconds=1)
        session.commit()
    resp = client.post("/api/v1/auth/pair", json={"code": body["code"]})
    assert resp.status_code == 400


def test_wx_login_dev_fallback_same_code_same_user(client):
    first = client.post("/api/v1/auth/wx-login", json={"code": "wx-code-abc"})
    assert first.status_code == 200
    b1 = first.json()
    assert b1["token"] and b1["user_id"]

    second = client.post("/api/v1/auth/wx-login", json={"code": "wx-code-abc"})
    assert second.json()["user_id"] == b1["user_id"]
    assert second.json()["token"] != b1["token"]

    other = client.post("/api/v1/auth/wx-login", json={"code": "wx-code-xyz"})
    assert other.json()["user_id"] != b1["user_id"]

    # token 可用于访问任务接口
    resp = client.get(
        "/api/v1/jobs/nonexistent", headers={"Authorization": f"Bearer {b1['token']}"}
    )
    assert resp.status_code == 404


def test_auth_ownership_enforced(client, rental_payload):
    a = client.post("/api/v1/auth/wx-login", json={"code": "user-a"}).json()
    b = client.post("/api/v1/auth/wx-login", json={"code": "user-b"}).json()
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"Authorization": f"Bearer {a['token']}"},
    )
    job_id = resp.json()["job_id"]
    # 有主任务：匿名不可读/导出/删除/兑换/模拟支付
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 403
    assert client.get(f"/api/v1/jobs/{job_id}/export").status_code == 403
    assert client.delete(f"/api/v1/jobs/{job_id}").status_code == 403
    assert (
        client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-PAY"}).status_code
        == 403
    )
    assert client.post(f"/api/v1/jobs/{job_id}/mock-pay").status_code == 403
    # 本人 token 可访问
    assert (
        client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {a['token']}"}).status_code
        == 200
    )
    # 他人 token 被拒
    assert (
        client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {b['token']}"}).status_code
        == 403
    )
    # 他人 token 删除/导出也被拒
    assert (
        client.delete(
            f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {b['token']}"}
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/jobs/{job_id}/export", headers={"Authorization": f"Bearer {b['token']}"}
        ).status_code
        == 403
    )
    # 无效 token 401（在任务仍存在时检查）
    assert (
        client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer bad"}).status_code
        == 401
    )
    # 本人可删除
    assert (
        client.delete(
            f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {a['token']}"}
        ).status_code
        == 200
    )
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 404


def test_events_recorded(client):
    resp = client.post(
        "/api/v1/events",
        json={
            "name": "upload_start",
            "utm_source": "xiaohongshu",
            "utm_medium": "note",
            "utm_campaign": "c1",
            "props": {"files": 2},
        },
    )
    assert resp.status_code == 202
    from app import db
    from app.models import Event

    with db.get_session_factory()() as session:
        events = session.query(Event).all()
        assert len(events) == 1
        assert events[0].name == "upload_start"
        assert events[0].utm_source == "xiaohongshu"


def test_upload_validation_errors(client):
    # 既没有文件也没有文本
    assert client.post("/api/v1/jobs", data={}).status_code == 400
    # 非法 JSON
    assert client.post("/api/v1/jobs", data={"text_payload": "{bad"}).status_code == 400
    # 空 blocks
    assert (
        client.post("/api/v1/jobs", data={"text_payload": json.dumps({"blocks": []})}).status_code
        == 400
    )
    # 不支持的扩展名
    resp = client.post(
        "/api/v1/jobs",
        files=[("file", ("note.txt", b"hello", "text/plain"))],
    )
    assert resp.status_code == 400
    # 空文件
    resp = client.post(
        "/api/v1/jobs",
        files=[("file", ("empty.pdf", b"", "application/pdf"))],
    )
    assert resp.status_code == 400


def _make_pdf(path: str, pages_text: list[str]) -> None:
    import fitz  # PyMuPDF

    doc = fitz.open()
    for text in pages_text:
        page = doc.new_page()
        y = 72
        for line in text.splitlines():
            page.insert_text((72, y), line, fontname="china-s", fontsize=12)
            y += 20
    doc.save(path)
    doc.close()


def test_pdf_upload_multi_file_flow(client, settings_env, tmp_path):
    pdf_path = str(tmp_path / "contract.pdf")
    _make_pdf(
        pdf_path,
        [
            "第一条 租赁期限一年。\n第二条 押金5000元，租赁期满后押金不予退还。",
            "第三条 甲方有权随时收回房屋。\n第四条 最终解释权归甲方所有。",
        ],
    )
    with open(pdf_path, "rb") as fh:
        resp = client.post(
            "/api/v1/jobs",
            files=[
                ("file", ("contract.pdf", fh, "application/pdf")),
                ("file", ("page3.pdf", open(pdf_path, "rb"), "application/pdf")),
            ],
        )
    assert resp.status_code == 202, resp.text
    created = resp.json()
    job_id, headers = created["job_id"], _job_headers(created)
    data = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert data["status"] == "done", data
    assert data["report"]["summary"]["total_risks"] >= 3
    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        # 两个 2 页 PDF 页码累加为 4 页
        assert job.page_count == 4
        saved = json.loads(job.file_path)
        assert len(saved) == 2 and all(os.path.exists(p) for p in saved)
        paths = list(saved)

    # 删除任务同时删除上传文件
    assert client.delete(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 200
    assert all(not os.path.exists(p) for p in paths)


def test_cleanup_expired_removes_jobs_and_files(client, settings_env, rental_payload):
    import datetime as dt

    from app import db
    from app.models import Job, utcnow
    from app.services.pipeline import cleanup_expired

    job_id = _create_text_job(client, rental_payload)["job_id"]
    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        job.expires_at = utcnow() - dt.timedelta(seconds=10)
        session.commit()

    # 过期任务接口视为不存在
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 404

    assert cleanup_expired(settings_env) == 1
    with db.get_session_factory()() as session:
        assert session.get(Job, job_id) is None
    assert cleanup_expired(settings_env) == 0
