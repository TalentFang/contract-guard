"""数据库引擎与会话管理（SQLAlchemy 2.x，兼容 SQLite 本地与 PostgreSQL 生产）。"""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, delete, event, func, inspect, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
_engine_url: str | None = None

# M2 迁移串行化锁：PostgreSQL 使用会话级 advisory lock；SQLite 使用进程内锁 + 文件锁。
_M2_INIT_LOCK_KEY = 0x4D32414E
_sqlite_init_thread_lock = threading.Lock()


@contextmanager
def _migration_lock(engine: Engine):
    """跨进程串行化 create_all + 补列/回填/历史清理，避免并发竞态。"""
    if engine.dialect.name == "postgresql":
        lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        locked = False
        try:
            lock_conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _M2_INIT_LOCK_KEY})
            locked = True
            yield
        finally:
            if locked:
                try:
                    lock_conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": _M2_INIT_LOCK_KEY}
                    )
                except Exception:  # noqa: BLE001 —— 连接关闭自动释放
                    pass
            lock_conn.close()
        return

    db_path = engine.url.database
    if engine.dialect.name == "sqlite" and db_path and db_path not in (":memory:", ""):
        lock_path = f"{db_path}.init.lock"
        with _sqlite_init_thread_lock:
            fh = open(lock_path, "a+")
            fcntl_mod = None
            try:
                try:
                    import fcntl as fcntl_mod  # type: ignore[no-redef]
                    fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_EX)
                except ImportError:
                    fcntl_mod = None
                yield
            finally:
                if fcntl_mod is not None:
                    try:
                        fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_UN)
                    except Exception:  # noqa: BLE001
                        pass
                fh.close()
        return

    with _sqlite_init_thread_lock:
        yield


def _make_engine(url: str) -> Engine:
    kwargs: dict = {"pool_pre_ping": True, "future": True}
    if url.startswith("sqlite"):
        # SQLite 在 API + 内联 worker 多线程下共享连接
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def configure(url: str | None = None) -> None:
    """（重新）绑定数据库引擎；测试和 CLI 可传入临时数据库 URL。"""
    global _engine, _session_factory, _engine_url
    if url is None:
        from .config import get_settings

        url = get_settings().database_url
    if _engine is not None:
        _engine.dispose()
    _engine = _make_engine(url)
    _session_factory = sessionmaker(
        bind=_engine, autoflush=False, expire_on_commit=False, class_=Session
    )
    _engine_url = url


def get_engine() -> Engine:
    if _engine is None:
        configure()
    assert _engine is not None
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        configure()
    assert _session_factory is not None
    return _session_factory


def _column_length(column: dict) -> int | None:
    """从 inspector 列信息解析 VARCHAR(n) 的声明长度（无法解析返回 None）。"""
    raw = column.get("type")
    length = getattr(raw, "length", None)
    if isinstance(length, int):
        return length
    import re

    match = re.search(r"\((\d+)\)", str(raw or ""))
    return int(match.group(1)) if match else None


def _run_light_migrations(engine: Engine) -> None:
    """轻量幂等迁移：补列 + 扩宽 code 列（旧短码作废，create_all 不会改旧列）。"""
    inspector = inspect(engine)

    # 1) jobs.revision（旧库补列）
    if inspector.has_table("jobs"):
        columns = {c["name"] for c in inspector.get_columns("jobs")}
        if "revision" not in columns:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text("ALTER TABLE jobs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
                    )
            except (OperationalError, ProgrammingError, IntegrityError):
                # 多进程同时启动（api + worker）时可能并发补列；确认列已存在则视为成功
                inspector = inspect(engine)
                columns = {c["name"] for c in inspector.get_columns("jobs")}
                if "revision" not in columns:
                    raise

    # 2) 兑换码/配对码/权益码列扩宽到 VARCHAR(64)：旧 8 位短码随机空间不足
    #    PostgreSQL 必须显式 ALTER COLUMN TYPE；SQLite 不强制 VARCHAR 长度，兼容跳过。
    if engine.dialect.name == "postgresql":
        targets = ("redeem_codes", "pairing_codes", "entitlements")
        for table in targets:
            inspector = inspect(engine)
            if not inspector.has_table(table):
                continue
            cols = {c["name"]: c for c in inspector.get_columns(table)}
            col = cols.get("code")
            if col is None:
                continue
            length = _column_length(col)
            if length is not None and length >= 64:
                continue
            try:
                # 每张表使用独立事务：单表 ALTER 失败回滚后不会污染后续表/校验查询
                with engine.begin() as conn:
                    conn.execute(
                        text(f"ALTER TABLE {table} ALTER COLUMN code TYPE VARCHAR(64)")
                    )
            except (OperationalError, ProgrammingError, IntegrityError):
                # 多进程并发迁移：事务已回滚，重新用新连接确认列已扩宽则视为成功
                fresh = {
                    c["name"]: c for c in inspect(engine).get_columns(table)
                }
                fresh_len = _column_length(fresh.get("code", {}))
                if fresh_len is None or fresh_len < 64:
                    raise

    # 3) 旧短码作废（幂等，SQLite/PostgreSQL 均执行）：
    #    未使用的旧兑换码（新格式为 CG- + 32 hex = 35 字符）置为过期；
    #    旧配对码（新格式为 32 位 hex）直接删除，短码随机空间不足不可继续使用。
    from .models import PairingCode, RedeemCode, utcnow

    now = utcnow()
    with engine.begin() as conn:
        conn.execute(
            update(RedeemCode)
            .where(RedeemCode.used_at.is_(None), func.length(RedeemCode.code) != 35)
            .values(expires_at=now - dt.timedelta(seconds=1))
        )
        conn.execute(delete(PairingCode).where(func.length(PairingCode.code) != 32))

    _run_analytics_migrations(engine)


def _add_column(engine: Engine, table: str, column: str, ddl: str) -> None:
    """幂等补列（SQLite/PostgreSQL 通用）；并发补列失败时确认列已存在即视为成功。"""
    inspector = inspect(engine)
    if not inspector.has_table(table):
        return
    if column in {c["name"] for c in inspector.get_columns(table)}:
        return
    try:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    except (OperationalError, ProgrammingError, IntegrityError):
        fresh = {c["name"] for c in inspect(engine).get_columns(table)}
        if column not in fresh:
            raise


def _create_index(engine: Engine, sql: str) -> None:
    """幂等建索引（SQLite/PostgreSQL 均支持 IF NOT EXISTS）。"""
    try:
        with engine.begin() as conn:
            conn.execute(text(sql))
    except (OperationalError, ProgrammingError, IntegrityError):
        # 多进程并发建索引/索引已存在：重新查询确认后忽略
        name = sql.split("INDEX IF NOT EXISTS", 1)[1].strip().split()[0]
        if not any(ix.get("name") == name for ix in inspect(engine).get_indexes(
            sql.split(" ON ", 1)[1].split("(", 1)[0].strip()
        )):
            raise


def _run_analytics_migrations(engine: Engine) -> None:
    """M2 埋点迁移：可空新列、索引、Job.analytics_id 回填、历史事件最小化（仅一次）。

    仅新增可空列/索引，M1 代码可在迁移后的库上继续运行；历史 Event 清理不可逆，
    用 schema_migrations 标记确保重复启动不会误删 M2 新事件。
    """
    try:
        inspector = inspect(engine)
        if not (inspector.has_table("jobs") and inspector.has_table("events")):
            return
    except Exception:  # noqa: BLE001 —— 非标准/测试替身引擎或表未就绪时跳过
        return
    # 1) 新列（全部可空，带默认值仅限非敏感空值）
    event_columns = [
        ("event_id", "VARCHAR(64)"),
        ("source", "VARCHAR(16)"),
        ("anon_id", "VARCHAR(64)"),
        ("session_id", "VARCHAR(64)"),
        ("job_ref", "VARCHAR(32)"),
        ("occurred_at", "TIMESTAMP" if engine.dialect.name == "postgresql" else "DATETIME"),
        ("page_path", "VARCHAR(200)"),
        ("referrer", "VARCHAR(255)"),
        ("utm_term", "VARCHAR(120)"),
        ("utm_content", "VARCHAR(120)"),
    ]
    for column, ddl in event_columns:
        _add_column(engine, "events", column, ddl)
    job_columns = [
        ("analytics_id", "VARCHAR(32)"),
        ("anon_id", "VARCHAR(64)"),
        ("session_id", "VARCHAR(64)"),
    ]
    for column, ddl in job_columns:
        _add_column(engine, "jobs", column, ddl)

    # 2) 索引
    for sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_events_event_id ON events (event_id)",
        "CREATE INDEX IF NOT EXISTS ix_events_source ON events (source)",
        "CREATE INDEX IF NOT EXISTS ix_events_job_ref ON events (job_ref)",
        "CREATE INDEX IF NOT EXISTS ix_events_created_at ON events (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_events_anon_name_created_at ON events (anon_id, name, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_events_anon_created_at ON events (anon_id, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_events_name_created_at ON events (name, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_events_source_created_at ON events (source, created_at)",
    ):
        _create_index(engine, sql)

    # 3) 回填 Job.analytics_id（随机 128bit，冲突重试，幂等；用原生 SQL 兼容旧表缺列）
    import secrets as _secrets

    with engine.begin() as conn:
        rows = conn.execute(
            text("SELECT id FROM jobs WHERE analytics_id IS NULL")
        ).fetchall()
        for (job_id,) in rows:
            for _ in range(5):
                candidate = _secrets.token_hex(16)
                try:
                    with conn.begin_nested():
                        result = conn.execute(
                            text(
                                "UPDATE jobs SET analytics_id = :candidate "
                                "WHERE id = :id AND analytics_id IS NULL"
                            ),
                            {"candidate": candidate, "id": job_id},
                        )
                    if result.rowcount:
                        break
                    # 另一进程已回填：幂等跳过
                    if conn.execute(
                        text("SELECT 1 FROM jobs WHERE id = :id AND analytics_id IS NOT NULL"),
                        {"id": job_id},
                    ).first():
                        break
                except IntegrityError:
                    # 唯一冲突：换随机候选重试
                    continue
    _create_index(
        engine, "CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_analytics_id ON jobs (analytics_id)"
    )

    # 4) 历史 Event 最小化：仅执行一次（标记表幂等）
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "name VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            )
        )
    marker = "m2_analytics_events_scrub"
    with engine.begin() as conn:
        applied = conn.execute(
            text("SELECT 1 FROM schema_migrations WHERE name = :name"), {"name": marker}
        ).first()
        if applied is None:
            # 不可逆：清空历史 props/utm/user_id/job_id，仅保留 name/created_at/id
            conn.execute(
                text(
                    "UPDATE events SET props = '{}', user_id = NULL, job_id = NULL, "
                    "utm_source = NULL, utm_medium = NULL, utm_campaign = NULL"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :at) "
                    "ON CONFLICT (name) DO NOTHING"
                ),
                {"name": marker, "at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)},
            )


def init_db(url: str | None = None) -> None:
    """建表 + 轻量补列迁移（MVP 阶段不引入 Alembic）。"""
    if url is not None:
        configure(url)
    from . import analytics_audit, models  # noqa: F401  确保模型已注册

    engine = get_engine()
    with _migration_lock(engine):
        Base.metadata.create_all(bind=engine)
        _run_light_migrations(engine)


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个会话。"""
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()
