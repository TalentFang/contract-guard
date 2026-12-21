"""数据库引擎与会话管理（SQLAlchemy 2.x，兼容 SQLite 本地与 PostgreSQL 生产）。"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator

from sqlalchemy import create_engine, delete, event, func, insert, inspect, or_, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
_engine_url: str | None = None
# PostgreSQL 建表/补列迁移跨进程串行化；SQLite 为文件级串行，无需 advisory lock。
_M2_INIT_LOCK_KEY = 0x43474D3241444D4E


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


def _has_column(engine: Engine, table: str, column: str) -> bool:
    inspector = inspect(engine)
    if not inspector.has_table(table):
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def _add_column_if_missing(engine: Engine, table: str, column: str, sql_type: str) -> None:
    """跨 SQLite/PostgreSQL 幂等补列；并发 ADD COLUMN 冲突后重查确认。"""
    if not inspect(engine).has_table(table) or _has_column(engine, table, column):
        return
    try:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
    except (OperationalError, ProgrammingError):
        if not _has_column(engine, table, column):
            raise


def _create_index_if_missing(
    engine: Engine, name: str, table: str, columns: tuple[str, ...], *, unique: bool = False
) -> None:
    """跨 SQLite/PostgreSQL 幂等建索引（IF NOT EXISTS；并发失败后确认索引已存在）。"""
    inspector = inspect(engine)
    if not inspector.has_table(table):
        return
    get_columns = getattr(inspector, "get_columns", None)
    if callable(get_columns):
        existing_columns = {c["name"] for c in get_columns(table)}
        # 兼容旧库/测试替身：目标列尚不存在（由补列迁移负责）时跳过建索引
        if any(col not in existing_columns for col in columns):
            return
    get_indexes = getattr(inspector, "get_indexes", None)
    if not callable(get_indexes):
        return
    existing = {idx["name"] for idx in get_indexes(table)}
    if name in existing:
        return
    cols = ", ".join(columns)
    kind = "UNIQUE INDEX" if unique else "INDEX"
    try:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE {kind} IF NOT EXISTS {name} ON {table} ({cols})"))
    except (OperationalError, ProgrammingError):
        fresh = inspect(engine)
        existing = {idx["name"] for idx in fresh.get_indexes(table)}
        if name not in existing:
            raise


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

    # 4) M2 A：redeem_codes 作废字段 + 索引 + legacy 批次归并（幂等）
    _run_m2_admin_migrations(engine)


def _run_m2_admin_migrations(engine: Engine) -> None:
    """M2 发码管理增量迁移：只增列/索引、旧码归入 legacy 批次，可重复执行。"""
    probe = inspect(engine)
    if not callable(getattr(probe, "get_indexes", None)):
        return
    is_pg = engine.dialect.name == "postgresql"
    _add_column_if_missing(engine, "redeem_codes", "voided_at", "TIMESTAMP NULL" if is_pg else "DATETIME NULL")
    _add_column_if_missing(engine, "redeem_codes", "void_reason", "VARCHAR(120) NULL")
    _create_index_if_missing(engine, "ix_redeem_codes_batch_id", "redeem_codes", ("batch_id",))
    _create_index_if_missing(engine, "ix_redeem_codes_used_at", "redeem_codes", ("used_at",))
    _create_index_if_missing(engine, "ix_redeem_codes_expires_at", "redeem_codes", ("expires_at",))
    _create_index_if_missing(engine, "ix_redeem_codes_voided_at", "redeem_codes", ("voided_at",))
    _create_index_if_missing(engine, "ix_audit_logs_created_at", "audit_logs", ("created_at",))
    _create_index_if_missing(engine, "ix_audit_logs_action_created_at", "audit_logs", ("action", "created_at"))
    _create_index_if_missing(engine, "ix_audit_logs_batch_id_created_at", "audit_logs", ("batch_id", "created_at"))

    if not inspect(engine).has_table("redeem_codes") or not inspect(engine).has_table("redeem_batches"):
        return
    code_columns = {c["name"] for c in inspect(engine).get_columns("redeem_codes")}
    if "batch_id" not in code_columns:
        return
    from .models import RedeemBatch, RedeemCode, utcnow

    try:
        with engine.begin() as conn:
            code_count = conn.execute(select(func.count()).select_from(RedeemCode)).scalar() or 0
            if not code_count:
                return
            legacy = conn.execute(select(RedeemBatch.id).where(RedeemBatch.id == "legacy")).first()
            if legacy is None:
                min_created = conn.execute(select(func.min(RedeemCode.created_at))).scalar()
                conn.execute(
                    insert(RedeemBatch).values(
                        id="legacy",
                        name="历史导入（M2 前）",
                        note=None,
                        source="legacy",
                        created_at=min_created or utcnow(),
                        expires_at=None,
                        created_by="migration",
                    )
                )
            # 无批次或指向不存在批次的旧码统一归入 legacy；已有有效批次的码不动
            valid_batch_ids = select(RedeemBatch.id)
            conn.execute(
                update(RedeemCode)
                .where(
                    or_(
                        RedeemCode.batch_id.is_(None),
                        RedeemCode.batch_id.not_in(valid_batch_ids),
                    )
                )
                .values(batch_id="legacy")
            )
    except IntegrityError:
        # 并发启动时另一个进程已创建 legacy 批次；后续归并更新幂等，重新执行即可
        with engine.begin() as conn:
            valid_batch_ids = select(RedeemBatch.id)
            conn.execute(
                update(RedeemCode)
                .where(
                    or_(
                        RedeemCode.batch_id.is_(None),
                        RedeemCode.batch_id.not_in(valid_batch_ids),
                    )
                )
                .values(batch_id="legacy")
            )


def _init_schema_and_migrate(engine: Engine) -> None:
    Base.metadata.create_all(bind=engine)
    _run_light_migrations(engine)


def init_db(url: str | None = None) -> None:
    """建表 + 轻量补列迁移（MVP 阶段不引入 Alembic）。

    PostgreSQL 多进程/多实例同时启动时，CREATE TABLE/INDEX 的 IF NOT EXISTS
    在并发下仍可能因系统目录唯一约束失败；使用会话级 advisory lock 将
    建表与补列迁移串行化，锁随连接关闭自动释放。
    """
    if url is not None:
        configure(url)
    from . import models  # noqa: F401  确保模型已注册

    engine = get_engine()
    if engine.dialect.name != "postgresql":
        _init_schema_and_migrate(engine)
        return
    lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    locked = False
    try:
        lock_conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _M2_INIT_LOCK_KEY})
        locked = True
        _init_schema_and_migrate(engine)
    finally:
        if locked:
            try:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": _M2_INIT_LOCK_KEY}
                )
            except Exception:
                pass
        lock_conn.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个会话。"""
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()
