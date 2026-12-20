"""数据库引擎与会话管理（SQLAlchemy 2.x，兼容 SQLite 本地与 PostgreSQL 生产）。"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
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


def _run_light_migrations(engine: Engine) -> None:
    """轻量幂等迁移：兼容旧库补列与配对码列宽升级（MVP 不引入 Alembic）。"""
    inspector = inspect(engine)
    if inspector.has_table("jobs"):
        columns = {c["name"] for c in inspector.get_columns("jobs")}
        if "access_token_hash" not in columns:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "ALTER TABLE jobs ADD COLUMN access_token_hash VARCHAR(64) NOT NULL DEFAULT ''"
                        )
                    )
            except (OperationalError, ProgrammingError):
                inspector = inspect(engine)
                if "access_token_hash" not in {c["name"] for c in inspector.get_columns("jobs")}:
                    raise
        if "revision" not in columns:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text("ALTER TABLE jobs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
                    )
            except (OperationalError, ProgrammingError):
                inspector = inspect(engine)
                if "revision" not in {c["name"] for c in inspector.get_columns("jobs")}:
                    raise
    if inspector.has_table("pairing_codes"):
        col = next(
            (c for c in inspector.get_columns("pairing_codes") if c["name"] == "code"), None
        )
        length = getattr(col["type"], "length", None) if col else None
        # SQLite 的字符串列宽不强制；PostgreSQL 需要显式扩列以容纳 22 位高熵配对码
        if length is not None and length < 32 and engine.dialect.name != "sqlite":
            try:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE pairing_codes ALTER COLUMN code TYPE VARCHAR(32)"))
            except (OperationalError, ProgrammingError):
                raise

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
