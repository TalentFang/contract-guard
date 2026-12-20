"""小程序/扩展兼容与新增能力测试：CORS、逐张追加上传、Bearer 鉴权、模拟支付码、worker、LLM 重试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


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


def _pdf_bytes(tmp_path: Path, name: str, pages_text: list[str]) -> bytes:
    path = tmp_path / name
    _make_pdf(str(path), pages_text)
    return path.read_bytes()


def _create_text_job_created(client, payload, headers=None) -> dict:
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(payload, ensure_ascii=False)},
        headers=headers or {},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def _create_text_job(client, payload, headers=None) -> str:
    return _create_text_job_created(client, payload, headers)["job_id"]


def _job_headers(created: dict) -> dict:
    return {"X-Job-Token": created["access_token"]}


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:5173",
        "https://contract-guard.example.com",
        "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        "moz-extension://1234-5678",
    ],
)
def test_cors_preflight_allows_web_and_extension_origins(client, origin):
    resp = client.options(
        "/api/v1/jobs",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert resp.status_code == 200, resp.text
    # 默认 CORS_ORIGINS=*；配置白名单时扩展来源由 allow_origin_regex 单独放行
    assert resp.headers.get("access-control-allow-origin") in {origin, "*"}
    allowed_headers = resp.headers.get("access-control-allow-headers", "").lower()
    assert allowed_headers == "*" or "authorization" in allowed_headers


def test_cors_preflight_with_explicit_whitelist(settings_env):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings_env.cors_origins = "http://localhost:5173"
    test_app = create_app()
    with TestClient(test_app) as c:
        for origin in [
            "http://localhost:5173",
            "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
            "moz-extension://1234-5678",
        ]:
            resp = c.options(
                "/api/v1/jobs",
                headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
            )
            assert resp.status_code == 200
            assert resp.headers.get("access-control-allow-origin") == origin
        blocked = c.options(
            "/api/v1/jobs",
            headers={"Origin": "https://evil.example.net", "Access-Control-Request-Method": "POST"},
        )
        assert blocked.headers.get("access-control-allow-origin") is None


def test_append_upload_merges_into_same_job(client, tmp_path):
    pdf1 = _pdf_bytes(tmp_path, "p1.pdf", ["第一条 租赁期限一年。\n第二条 押金5000元，租赁期满后押金不予退还。"])
    pdf2 = _pdf_bytes(tmp_path, "p2.pdf", ["第三条 甲方有权随时收回房屋。\n第四条 最终解释权归甲方所有。"])

    first = client.post(
        "/api/v1/jobs",
        files=[("file", ("p1.pdf", pdf1, "application/pdf"))],
    )
    assert first.status_code == 202, first.text
    created = first.json()
    job_id = created["job_id"]
    headers = _job_headers(created)

    # 第二张起带 job_id 追加，合并进同一个 job 并重新处理
    second = client.post(
        "/api/v1/jobs",
        data={"job_id": job_id},
        files=[("file", ("p2.pdf", pdf2, "application/pdf"))],
        headers=headers,
    )
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] == job_id

    data = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert data["status"] == "done", data
    report = data["report"]
    assert report["summary"]["total_risks"] >= 3

    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        assert job.page_count == 2
        paths = json.loads(job.file_path)
        assert len(paths) == 2
        assert job.payload is None

    # 追加模式错误校验
    assert (
        client.post(
            "/api/v1/jobs",
            data={"job_id": job_id},
            files=[],
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/jobs",
            data={"job_id": job_id, "text_payload": json.dumps({"blocks": [{"page_no": 1, "text": "x"}]})},
            files=[("file", ("p3.pdf", pdf1, "application/pdf"))],
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/jobs",
            data={"job_id": "no-such-job"},
            files=[("file", ("p3.pdf", pdf1, "application/pdf"))],
        ).status_code
        == 404
    )


def test_append_upload_ownership_with_bearer_token(client, tmp_path, rental_payload):
    pdf = _pdf_bytes(tmp_path, "p1.pdf", ["第一条 押金5000元，租赁期满后押金不予退还。"])
    owner = client.post("/api/v1/auth/wx-login", json={"code": "wx-owner"}).json()
    other = client.post("/api/v1/auth/wx-login", json={"code": "wx-other"}).json()

    created = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
        headers={"Authorization": f"Bearer {owner['token']}"},
    )
    assert created.status_code == 202
    job_id = created.json()["job_id"]

    # 他人 Bearer token 不能追加到该任务
    denied = client.post(
        "/api/v1/jobs",
        data={"job_id": job_id},
        files=[("file", ("p2.pdf", pdf, "application/pdf"))],
        headers={"Authorization": f"Bearer {other['token']}"},
    )
    assert denied.status_code == 403

    # 本人 Bearer token 可以追加（文件类任务）
    pdf_owner = _pdf_bytes(tmp_path, "owner1.pdf", ["第一条 押金5000元，租赁期满后押金不予退还。"])
    own_job = client.post(
        "/api/v1/jobs",
        files=[("file", ("owner1.pdf", pdf_owner, "application/pdf"))],
        headers={"Authorization": f"Bearer {owner['token']}"},
    ).json()["job_id"]
    appended = client.post(
        "/api/v1/jobs",
        data={"job_id": own_job},
        files=[("file", ("p2.pdf", pdf, "application/pdf"))],
        headers={"Authorization": f"Bearer {owner['token']}"},
    )
    assert appended.status_code == 202, appended.text
    assert client.get(
        f"/api/v1/jobs/{own_job}", headers={"Authorization": f"Bearer {owner['token']}"}
    ).json()["status"] == "done"


def test_mock_redeem_codes_and_switch(client, settings_env, rental_payload):
    for code in ["MOCK-PAY", "mock-unlock", "CG-MOCK"]:
        created = _create_text_job_created(client, rental_payload)
        job_id, headers = created["job_id"], _job_headers(created)
        resp = client.post(
            f"/api/v1/jobs/{job_id}/redeem", json={"code": code}, headers=headers
        )
        assert resp.status_code == 200 and resp.json() == {"unlocked": True}, (code, resp.text)
        report = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["report"]
        assert report["unlocked"] is True

    # 只认精确演示码，任意 MOCK-XXXX 不再放行（统一错误文案）
    created = _create_text_job_created(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    bad = client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-ABCD"}, headers=headers)
    assert bad.status_code == 400

    # 关闭模拟支付后：MOCK 系列失效，/mock-pay 返回 403
    settings_env.allow_mock_payment = False
    created = _create_text_job_created(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    bad_disabled = client.post(
        f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-PAY"}, headers=headers
    )
    assert bad_disabled.status_code == 400
    assert client.post(f"/api/v1/jobs/{job_id}/mock-pay", headers=headers).status_code == 403


def test_worker_run_once_processes_queued_job(client, settings_env, rental_payload):
    from app import worker

    settings_env.worker_inline = False
    created = _create_text_job_created(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    # 非内联模式：任务停留在 queued，等待 worker 领取
    assert client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["status"] == "queued"

    assert worker.run_once(settings_env) is True
    data = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert data["status"] == "done", data

    # 无任务可做时返回 False
    assert worker.run_once(settings_env) is False


def test_worker_run_forever_once(client, settings_env, rental_payload):
    from app import worker

    settings_env.worker_inline = False
    created = _create_text_job_created(client, rental_payload)
    job_id, headers = created["job_id"], _job_headers(created)
    processed = worker.run_forever(settings_env, once=True)
    assert processed == 1
    assert client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["status"] == "done"


def test_fixture_contracts_end_to_end(client):
    cases = {
        "rental_contract.txt": ({"Z01", "Z08", "Z09", "G01"}, "租房"),
        "labor_contract.txt": ({"L01", "L02", "L04", "L05", "L06", "L07"}, "劳动"),
        "insurance_contract.txt": ({"B01", "B02", "B03", "B04", "G02", "G04"}, "保险"),
    }
    for filename, (expected_rules, scenario) in cases.items():
        text = (FIXTURES / filename).read_text(encoding="utf-8")
        created = _create_text_job_created(client, {"blocks": [{"page_no": 1, "text": text}], "filename": filename})
        job_id, headers = created["job_id"], _job_headers(created)
        data = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        assert data["status"] == "done", (filename, data)
        from app import db
        from app.models import Job

        with db.get_session_factory()() as session:
            job = session.get(Job, job_id)
            assert job.scenario == scenario
            assert job.engine_mode == "rule-only"
        # 解锁后检查命中的规则 id 集合
        assert client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": "MOCK-PAY"}, headers=headers).status_code == 200
        report = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()["report"]
        assert report["unlocked"] is True
        titles = " ".join(r["title"] for r in report["risks"])
        assert report["summary"]["total_risks"] >= len(expected_rules)
        assert titles
        for r in report["risks"]:
            assert r["level"] in {"high", "medium", "low"}
            assert r["page_no"] == 1
            from app.normalize import normalize_text

            assert r["quote"] and normalize_text(r["quote"]) in normalize_text(text)
            assert r["reason"] and r["fix"]


def test_llm_retry_on_invalid_quote(settings_env, monkeypatch):
    from app.parse import PageText
    from app.services import pipeline
    from app.split import split_clauses

    settings_env.llm_api_key = "test-key"
    pages = [PageText(page_no=1, text="第一条 押金5000元，租赁期满后押金不予退还。")]
    clauses = split_clauses(pages)
    calls: list[str | None] = []

    def fake_review(clauses, rules, scenario, settings, feedback=None):
        calls.append(feedback)
        if len(calls) == 1:
            return (
                [
                    {
                        "rule_id": "LLM",
                        "level": "medium",
                        "title": "编造的条款",
                        "quote": "完全不存在的编造内容",
                        "page_no": 1,
                        "reason": "r",
                        "fix": "f",
                    }
                ],
                None,
            )
        return (
            [
                {
                    "rule_id": "LLM",
                    "level": "high",
                    "title": "押金退还约定",
                    "quote": "租赁期满后押金不予退还",
                    "page_no": 1,
                    "reason": "不利于承租方",
                    "fix": "改为一周内退还押金",
                }
            ],
            None,
        )

    monkeypatch.setattr(pipeline, "review_with_llm", fake_review)
    findings, degrade = pipeline._run_llm_review(clauses, pages, [], {}, "租房", settings_env)
    assert degrade is None
    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] and "完全不存在的编造内容" in calls[1]
    assert len(findings) == 1
    assert findings[0]["title"] == "押金退还约定"
    assert findings[0]["page_no"] == 1


def test_llm_retry_still_invalid_drops_everything(settings_env, monkeypatch):
    from app.parse import PageText
    from app.services import pipeline
    from app.split import split_clauses

    settings_env.llm_api_key = "test-key"
    pages = [PageText(page_no=1, text="第一条 押金5000元，租赁期满后押金不予退还。")]
    clauses = split_clauses(pages)
    calls = 0

    def fake_review(clauses, rules, scenario, settings, feedback=None):
        nonlocal calls
        calls += 1
        return (
            [
                {
                    "rule_id": "LLM",
                    "level": "medium",
                    "title": "编造",
                    "quote": "依然不存在的编造内容二",
                    "page_no": 1,
                    "reason": "r",
                    "fix": "f",
                }
            ],
            None,
        )

    monkeypatch.setattr(pipeline, "review_with_llm", fake_review)
    findings, degrade = pipeline._run_llm_review(clauses, pages, [], {}, "租房", settings_env)
    assert calls == 2
    assert findings == []
    assert degrade is None


def test_llm_valid_first_time_no_retry(settings_env, monkeypatch):
    from app.parse import PageText
    from app.services import pipeline
    from app.split import split_clauses

    settings_env.llm_api_key = "test-key"
    pages = [PageText(page_no=1, text="第一条 押金5000元，租赁期满后押金不予退还。")]
    clauses = split_clauses(pages)
    calls = 0

    def fake_review(clauses, rules, scenario, settings, feedback=None):
        nonlocal calls
        calls += 1
        return (
            [
                {
                    "rule_id": "LLM",
                    "level": "medium",
                    "title": "押金退还约定",
                    "quote": "租赁期满后押金不予退还",
                    "page_no": 1,
                    "reason": "r",
                    "fix": "f",
                }
            ],
            None,
        )

    monkeypatch.setattr(pipeline, "review_with_llm", fake_review)
    findings, degrade = pipeline._run_llm_review(clauses, pages, [], {}, "租房", settings_env)
    assert calls == 1
    assert len(findings) == 1
    assert degrade is None
