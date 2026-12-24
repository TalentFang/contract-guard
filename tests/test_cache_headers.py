"""敏感 API 响应缓存头回归：任务/报告/解锁/凭据/管理/错误响应统一 no-store。"""

from __future__ import annotations

import json

import pytest

ADMIN_HEADERS = {"X-Admin-Token": "test-admin"}


def _create_job(client, rental_payload, filename="租赁合同.txt"):
    resp = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(rental_payload, ensure_ascii=False),
            "filename": filename,
        },
    )
    assert resp.status_code == 202, resp.text
    return resp


def _assert_no_store(resp, label: str) -> None:
    assert resp.status_code < 500, f"{label} unexpected status {resp.status_code}: {resp.text}"
    assert resp.headers.get("cache-control") == "no-store", f"{label} 缺少 Cache-Control: no-store"
    assert resp.headers.get("pragma") == "no-cache", f"{label} 缺少 Pragma: no-cache"


def test_sensitive_api_success_and_error_responses_no_store(client, rental_payload):
    # 健康检查不返回敏感内容，允许不设置 no-store
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.headers.get("cache-control") != "no-store"

    # 配对/登录响应含 token，必须不可缓存（成功与失败口径一致）
    _assert_no_store(client.post("/api/v1/auth/pair-code"), "pair-code")
    _assert_no_store(client.post("/api/v1/auth/pair", json={"code": "INVALID"}), "pair-error")
    _assert_no_store(client.post("/api/v1/auth/wx-login", json={"code": "dev-code"}), "wx-login")

    created = _create_job(client, rental_payload)
    _assert_no_store(created, "create-job")
    job_id = created.json()["job_id"]

    # 任务查询（含报告正文/解锁态）及 404 错误
    job = client.get(f"/api/v1/jobs/{job_id}")
    assert job.status_code == 200 and job.json()["status"] == "done"
    _assert_no_store(job, "get-job")
    _assert_no_store(client.get("/api/v1/jobs/not-exist"), "get-job-404")

    # Markdown 导出（文件下载类响应）
    exported = client.get(f"/api/v1/jobs/{job_id}/export")
    assert exported.status_code == 200
    _assert_no_store(exported, "export-job")

    # 兑换失败（400）、兑换成功（200）与 mock 解锁
    _assert_no_store(
        client.post(f"/api/v1/jobs/{job_id}/redeem", json={"code": "NOPE-0000"}),
        "redeem-error",
    )
    issued = client.post(
        "/api/v1/admin/redeem-codes", json={"count": 1}, headers=ADMIN_HEADERS
    )
    assert issued.status_code == 200
    _assert_no_store(issued, "admin-issue")
    code = issued.json()["codes"][0]
    second = _create_job(client, rental_payload).json()["job_id"]
    _assert_no_store(
        client.post(f"/api/v1/jobs/{second}/redeem", json={"code": code}),
        "redeem-ok",
    )
    third = _create_job(client, rental_payload).json()["job_id"]
    _assert_no_store(client.post(f"/api/v1/jobs/{third}/mock-pay"), "mock-pay")

    # 删除（含重复删除 404）
    _assert_no_store(client.delete(f"/api/v1/jobs/{job_id}"), "delete-job")
    _assert_no_store(client.delete(f"/api/v1/jobs/{job_id}"), "delete-job-404")


def test_sensitive_api_validation_and_method_errors_no_store(client):
    bad_body = client.post("/api/v1/jobs", data={})
    assert bad_body.status_code == 400
    _assert_no_store(bad_body, "create-job-400")

    wrong_method = client.put("/api/v1/jobs/not-exist")
    assert wrong_method.status_code == 405
    _assert_no_store(wrong_method, "job-405")

    missing_admin = client.get("/api/v1/admin/batches")
    assert missing_admin.status_code == 401
    _assert_no_store(missing_admin, "admin-401")


def test_no_store_keeps_cors_and_security_headers(client, rental_payload):
    created = _create_job(client, rental_payload)
    job_id = created.json()["job_id"]
    origin = "http://localhost:5173"
    resp = client.get(f"/api/v1/jobs/{job_id}", headers={"Origin": origin})
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("pragma") == "no-cache"
    assert resp.headers.get("access-control-allow-origin") == origin
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"

    preflight = client.options(
        f"/api/v1/jobs/{job_id}",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == origin
    assert preflight.headers.get("cache-control") == "no-store"
    assert preflight.headers.get("pragma") == "no-cache"
    assert preflight.headers.get("x-content-type-options") == "nosniff"


def test_unhandled_exception_500_headers_and_cors(settings_env):
    """未处理异常返回 500 JSON，同时保留安全头/no-store/CORS，且异常仍向上抛出。"""
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()

    @app.get("/api/v1/__test_boom")
    async def _boom():
        raise RuntimeError("test boom")

    origin = "http://localhost:5173"
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/__test_boom", headers={"Origin": origin})
        assert resp.status_code == 500
        assert resp.json() == {"detail": "服务器内部错误，请稍后重试"}
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("pragma") == "no-cache"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("access-control-allow-origin") == origin
        assert "Origin" in (resp.headers.get("vary") or "")

        # 浏览器扩展 Origin 与固定白名单同样放行
        ext_origin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
        ext_resp = client.get(
            "/api/v1/__test_boom", headers={"Origin": ext_origin}
        )
        assert ext_resp.status_code == 500
        assert ext_resp.headers.get("access-control-allow-origin") == ext_origin

        # 未在白名单中的 Origin 不下发 ACAO，但安全头/no-store 仍在
        bad = client.get(
            "/api/v1/__test_boom", headers={"Origin": "https://evil.example"}
        )
        assert bad.status_code == 500
        assert bad.headers.get("access-control-allow-origin") is None
        assert bad.headers.get("cache-control") == "no-store"
        assert bad.headers.get("pragma") == "no-cache"

    # 不吞异常：TestClient 默认模式下异常仍会抛出
    with pytest.raises(RuntimeError, match="test boom"):
        with TestClient(app) as raising_client:
            raising_client.get("/api/v1/__test_boom")


def test_admin_body_limit_413_headers_and_cors(client):
    """管理端超限 413 绕过常规中间件链，仍需补齐安全头、Pragma 与 CORS。"""
    origin = "http://localhost:5173"
    body = b"{" + b" " * (16 * 1024 + 10) + b"}"
    resp = client.post(
        "/api/v1/admin/redeem-codes",
        content=body,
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
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("access-control-allow-origin") == origin
    assert "Origin" in (resp.headers.get("vary") or "")

    bad = client.post(
        "/api/v1/admin/redeem-codes",
        content=body,
        headers={
            **ADMIN_HEADERS,
            "Content-Type": "application/json",
            "Origin": "https://evil.example",
        },
    )
    assert bad.status_code == 413
    assert bad.headers.get("access-control-allow-origin") is None
    assert bad.headers.get("cache-control") == "no-store"
    assert bad.headers.get("pragma") == "no-cache"
