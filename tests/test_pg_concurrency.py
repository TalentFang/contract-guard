"""PostgreSQL 并发 init_db 回归（A 发码管理迁移 + B 埋点迁移）。

B 组默认探测 127.0.0.1:5432（可用 CG_TEST_PG_URL 覆盖），不可用则整组 skip；
A 组需设置 CG_TEST_PG_ADMIN_DSN（指向可建库的 PostgreSQL 管理连接）后运行。
测试只创建/清理名称唯一的临时数据库，不触碰既有库数据。
"""

from __future__ import annotations

import multiprocessing as mp
import os
import secrets
import uuid

import pytest
from sqlalchemy import create_engine, inspect, text

# ── B 线（analytics）：CG_TEST_PG_URL ─────────────────────────────────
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


_B_PG_AVAILABLE = _pg_available()
_b_requires_pg = pytest.mark.skipif(
    not _B_PG_AVAILABLE, reason="local PostgreSQL test instance unavailable"
)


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


@_b_requires_pg
def test_pg_concurrent_init_db_fresh():
    name = "qa_b_conc_fresh_" + secrets.token_hex(4)
    _create_db(name)
    try:
        results = _run_concurrent(_dsn_sqlalchemy(name), n=4)
        assert results == ["ok"] * 4, results
    finally:
        _drop_db(name)


@_b_requires_pg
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


# ── A 线（admin）：CG_TEST_PG_ADMIN_DSN ───────────────────────────────
PG_ADMIN_DSN = os.environ.get("CG_TEST_PG_ADMIN_DSN", "")
_a_requires_pg = pytest.mark.skipif(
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


def _init_worker_a(url: str, barrier, results) -> None:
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
        ctx.Process(target=_init_worker_a, args=(url, barrier, results))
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


@_a_requires_pg
def test_pg_fresh_db_concurrent_init_db_all_succeed():
    name = _create_temp_db()
    url = _sqlalchemy_url(name)
    try:
        results = _run_concurrent_init(url)
        assert results == [("ok", "")] * 4, results
        _assert_schema(url)
    finally:
        _drop_temp_db(name)


@_a_requires_pg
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
