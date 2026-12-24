"""敏感 API 响应缓存头回归：任务/报告/解锁/凭据/管理/错误响应统一 no-store。"""

from __future__ import annotations

import json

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
