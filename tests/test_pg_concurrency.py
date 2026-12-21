"""M2 A 线：PostgreSQL 并发 init_db（建表/补列迁移）串行化测试。

默认跳过（SQLite 环境无需 PG）；设置 CG_TEST_PG_ADMIN_DSN 指向可建库的
PostgreSQL 管理连接（如 postgresql://test:test@127.0.0.1:5432/postgres）后运行。
测试只创建/清理名称唯一的临时数据库，不触碰既有库数据。
"""

from __future__ import annotations

import multiprocessing as mp
import os
import uuid

import pytest

PG_ADMIN_DSN = os.environ.get("CG_TEST_PG_ADMIN_DSN", "")
pytestmark = pytest.mark.skipif(
    not PG_ADMIN_DSN, reason="未设置 CG_TEST_PG_ADMIN_DSN，跳过 PostgreSQL 并发初始化测试"
)


def _sqlalchemy_url(db_name: str) -> str:
    base = PG_ADMIN_DSN.split("?", 1)[0]
    if base.startswith("postgresql://"):
        base = "postgresql+psycopg://" + base[len("postgresql://") :]
    elif base.startswith("postgres://"):
        base = "postgresql+psycopg://" + base[len("postgres://") :]
    head, _, _old_db = base.rpartition("/")
    return f"{head}/{db_name}"


def _psycopg_dsn(db_name: str) -> str:
    return _sqlalchemy_url(db_name).replace("postgresql+psycopg://", "postgresql://")


def _create_temp_db() -> str:
    import psycopg

    name = f"cg_m2_init_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    return name


def _drop_temp_db(name: str) -> None:
    import psycopg

    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _init_worker(url: str, barrier, results) -> None:
    try:
        barrier.wait(timeout=30)
        from app import db

        db.init_db(url)
        results.put(("ok", ""))
    except Exception as exc:  # noqa: BLE001 - 子进程结果回传
        results.put(("err", repr(exc)))


def _run_concurrent_init(url: str, workers: int = 4) -> list[tuple[str, str]]:
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(workers)
    results = ctx.Queue()
    procs = [
        ctx.Process(target=_init_worker, args=(url, barrier, results))
        for _ in range(workers)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=90)
        assert not proc.is_alive(), "并发 init_db 子进程超时"
        assert proc.exitcode == 0, f"子进程异常退出：{proc.exitcode}"
    return [results.get(timeout=5) for _ in range(workers)]


def _assert_schema(db_url: str) -> None:
    from sqlalchemy import create_engine, inspect

    engine = create_engine(db_url)
    try:
        inspector = inspect(engine)
        code_cols = {c["name"] for c in inspector.get_columns("redeem_codes")}
        assert {"voided_at", "void_reason"} <= code_cols
        audit_cols = {c["name"] for c in inspector.get_columns("audit_logs")}
        assert {"action", "actor", "batch_id", "detail"} <= audit_cols
        assert "ix_audit_logs_created_at" in {
            idx["name"] for idx in inspector.get_indexes("audit_logs")
        }
        assert "ix_redeem_codes_voided_at" in {
            idx["name"] for idx in inspector.get_indexes("redeem_codes")
        }
        assert "redeem_batches" in inspector.get_table_names()
    finally:
        engine.dispose()


def test_pg_fresh_db_concurrent_init_db_all_succeed():
    name = _create_temp_db()
    url = _sqlalchemy_url(name)
    try:
        results = _run_concurrent_init(url)
        assert results == [("ok", "")] * 4, results
        _assert_schema(url)
    finally:
        _drop_temp_db(name)


def test_pg_existing_old_db_concurrent_init_db_all_succeed():
    import psycopg

    name = _create_temp_db()
    url = _sqlalchemy_url(name)
    try:
        with psycopg.connect(_psycopg_dsn(name), autocommit=True) as conn:
            conn.execute(
                """
                CREATE TABLE redeem_codes (
                    code VARCHAR(35) NOT NULL PRIMARY KEY,
                    batch_id VARCHAR(64) NOT NULL,
                    note VARCHAR(120),
                    created_at TIMESTAMP NOT NULL,
                    expires_at TIMESTAMP,
                    used_at TIMESTAMP,
                    used_by_job_id VARCHAR(64)
                )
                """
            )
            conn.execute(
                "INSERT INTO redeem_codes (code, batch_id, note, created_at) "
                "VALUES ('CG-OLD-PG-1', 'legacy-batch', '旧库码', NOW())"
            )
        results = _run_concurrent_init(url)
        assert results == [("ok", "")] * 4, results
        _assert_schema(url)
        with psycopg.connect(_psycopg_dsn(name)) as conn:
            row = conn.execute(
                "SELECT batch_id FROM redeem_codes WHERE code = 'CG-OLD-PG-1'"
            ).fetchone()
            assert row == ("legacy",)
            batches = conn.execute("SELECT id FROM redeem_batches").fetchall()
            assert ("legacy",) in batches
    finally:
        _drop_temp_db(name)
