"""数据库引擎与会话管理（SQLAlchemy 2.x，兼容 SQLite 本地与 PostgreSQL 生产）。"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator

from sqlalchemy import create_engine, delete, event, func, inspect, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
_engine_url: str | None = None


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
            except (OperationalError, ProgrammingError):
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
            except (OperationalError, ProgrammingError):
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


def init_db(url: str | None = None) -> None:
    """建表 + 轻量补列迁移（MVP 阶段不引入 Alembic）。"""
    if url is not None:
        configure(url)
    from . import models  # noqa: F401  确保模型已注册

    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    _run_light_migrations(engine)


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个会话。"""
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()
