"""pytest 公共夹具：每个用例独立临时 SQLite 数据库 + 上传目录。"""

from __future__ import annotations

import pytest


@pytest.fixture()
def settings_env(tmp_path, monkeypatch):
    """隔离环境变量与数据库，返回已刷新的 Settings。"""
    db_path = tmp_path / "test.db"
    upload_dir = tmp_path / "uploads"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("ALLOW_MOCK_PAYMENT", "true")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("OCR_ENABLED", "false")
    monkeypatch.setenv("RETENTION_DAYS", "7")
    monkeypatch.setenv("DEV_AUTH_ENABLED", "true")
    monkeypatch.setenv("ANONYMOUS_JOBS_PER_HOUR", "1000")
    monkeypatch.setenv("JOBS_PER_USER_PER_DAY", "1000")
    monkeypatch.setenv("MAX_ACTIVE_JOBS", "1000")
    monkeypatch.setenv("MAX_ACTIVE_JOBS_PER_USER", "100")
    monkeypatch.setenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,https://contract-guard.example.com",
    )

    from app.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()

    from app import db
    from app import models  # noqa: F401  注册模型

    db.configure(settings.database_url)
    db.init_db()
    settings.ensure_dirs()
    from app.main import _reset_anonymous_limiter

    _reset_anonymous_limiter()
    yield settings
    _reset_anonymous_limiter()
    get_settings.cache_clear()


@pytest.fixture()
def client(settings_env):
    """TestClient（lifespan 启动；BackgroundTasks 同步执行）。"""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


SAMPLE_RENTAL_BLOCKS = [
    {
        "page_no": 1,
        "text": "第一条 租赁期限：自2026年1月1日起至2026年12月31日止。\n"
        "第二条 押金：乙方支付押金人民币5000元，租赁期满后押金不予退还。\n"
        "第三条 甲方有权随时收回房屋，乙方应在3日内搬离。",
    },
    {
        "page_no": 2,
        "text": "第四条 争议解决：因本合同产生的纠纷由甲方所在地人民法院管辖。\n"
        "第五条 本合同最终解释权归甲方所有。",
    },
]


@pytest.fixture()
def rental_payload():
    return {"blocks": SAMPLE_RENTAL_BLOCKS, "filename": "租赁合同.txt"}
