"""PostgreSQL 并发 init_db 回归（需本地 PG；默认连接 127.0.0.1:5432 test/test，可用 CG_TEST_PG_URL 覆盖）。

无 PG 环境时自动 skip，不影响 SQLite 全量测试。
"""

from __future__ import annotations

import multiprocessing as mp
import os
import secrets

import pytest
from sqlalchemy import create_engine, text

PG_ADMIN = os.environ.get("CG_TEST_PG_URL", "postgresql://test:test@127.0.0.1:5432/postgres")


def _pg_available() -> bool:
    try:
        eng = create_engine(PG_ADMIN, pool_pre_ping=True)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _pg_available(), reason="local PostgreSQL test instance unavailable")


def _init_worker(dsn: str, barrier, queue) -> None:
    from app import db

    try:
        barrier.wait(timeout=30)
        db.init_db(dsn)
        queue.put("ok")
    except Exception as exc:  # noqa: BLE001
        queue.put(f"{type(exc).__name__}: {exc}")


def _run_concurrent(dsn: str, n: int = 4) -> list[str]:
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(n)
    queue = ctx.Queue()
    procs = [ctx.Process(target=_init_worker, args=(dsn, barrier, queue)) for _ in range(n)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)
    results = []
    while not queue.empty():
        results.append(queue.get())
    assert len(results) == n, f"workers results={results} exitcodes={[p.exitcode for p in procs]}"
    return results


def _create_db(name: str) -> str:
    eng = create_engine(PG_ADMIN, isolation_level="AUTOCOMMIT")
    with eng.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    eng.dispose()
    base = PG_ADMIN.rsplit("/", 1)[0]
    return f"{base}/{name}"


def _drop_db(name: str) -> None:
    eng = create_engine(PG_ADMIN, isolation_level="AUTOCOMMIT")
    with eng.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    eng.dispose()


def _dsn_sqlalchemy(dbname: str) -> str:
    base = PG_ADMIN.rsplit("/", 1)[0]
    return f"{base}/{dbname}"


def test_pg_concurrent_init_db_fresh():
    name = "qa_b_conc_fresh_" + secrets.token_hex(4)
    _create_db(name)
    try:
        results = _run_concurrent(_dsn_sqlalchemy(name), n=4)
        assert results == ["ok"] * 4, results
    finally:
        _drop_db(name)


def test_pg_concurrent_init_db_legacy_m1_schema():
    name = "qa_b_conc_legacy_" + secrets.token_hex(4)
    _create_db(name)
    try:
        dsn = _dsn_sqlalchemy(name)
        eng = create_engine(dsn)
        with eng.begin() as conn:
            conn.execute(text(
                "CREATE TABLE jobs (id VARCHAR(32) PRIMARY KEY, user_id VARCHAR(64) DEFAULT '', "
                "created_at TIMESTAMP, expires_at TIMESTAMP)"
            ))
            conn.execute(text(
                "CREATE TABLE events (id SERIAL PRIMARY KEY, name VARCHAR(40), user_id VARCHAR(64), "
                "job_id VARCHAR(32), utm_source VARCHAR(80), utm_medium VARCHAR(80), "
                "utm_campaign VARCHAR(120), props JSON, created_at TIMESTAMP)"
            ))
            conn.execute(text("INSERT INTO jobs (id, created_at) VALUES ('j1', '2026-01-01 00:00:00')"))
            conn.execute(text(
                "INSERT INTO events (name, user_id, job_id, utm_source, props, created_at) "
                "VALUES ('upload', 'u-secret', 'j-secret', 'src', '{\"filename\":\"x.pdf\"}', '2026-01-01 00:00:00')"
            ))
        eng.dispose()
        results = _run_concurrent(dsn, n=4)
        assert results == ["ok"] * 4, results
        from sqlalchemy import inspect

        from app import db

        db.configure(dsn)
        inspector = inspect(db.get_engine())
        event_cols = {c["name"] for c in inspector.get_columns("events")}
        assert "event_id" in event_cols and "job_ref" in event_cols
        with db.get_session_factory()() as session:
            row = session.execute(text("SELECT analytics_id, length(analytics_id) FROM jobs WHERE id='j1'")).one()
            assert row[1] == 32
            old = session.execute(text("SELECT props, user_id, job_id, utm_source FROM events")).one()
            assert old[0] == {} and old[1] is None and old[2] is None and old[3] is None
    finally:
        _drop_db(name)
