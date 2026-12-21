"""M2 A 线：幂等迁移（SQLite 旧库补列/建索引/legacy 批次归并）。"""

from __future__ import annotations

from sqlalchemy import inspect, text

from app import db
from app.models import RedeemBatch, RedeemCode, utcnow

REQUIRED_COLUMNS = {
    "redeem_codes": {"voided_at", "void_reason"},
    "audit_logs": {"action", "actor", "batch_id", "entity_type", "entity_id", "detail", "request_id", "created_at"},
}
REQUIRED_INDEXES = {
    "redeem_codes": {
        "ix_redeem_codes_batch_id",
        "ix_redeem_codes_used_at",
        "ix_redeem_codes_expires_at",
        "ix_redeem_codes_voided_at",
    },
    "audit_logs": {
        "ix_audit_logs_action",
        "ix_audit_logs_batch_id",
        "ix_audit_logs_created_at",
        "ix_audit_logs_action_created_at",
        "ix_audit_logs_batch_id_created_at",
    },
}


def _assert_schema(engine) -> None:
    inspector = inspect(engine)
    for table, columns in REQUIRED_COLUMNS.items():
        actual = {c["name"] for c in inspector.get_columns(table)}
        assert columns <= actual, (table, columns - actual)
    for table, indexes in REQUIRED_INDEXES.items():
        actual = {idx["name"] for idx in inspector.get_indexes(table)}
        assert indexes <= actual, (table, indexes - actual)


def test_fresh_schema_and_repeated_init_idempotent(tmp_path):
    db.configure(f"sqlite+pysqlite:///{tmp_path / 'fresh.db'}")
    db.init_db()
    engine = db.get_engine()
    _assert_schema(engine)
    db.init_db()  # 重复执行不报错
    _assert_schema(engine)
    with db.get_session_factory()() as session:
        assert session.query(RedeemBatch).count() == 0
        assert session.query(RedeemCode).count() == 0
    from app.models import RedeemBatch as RB
    assert RB.__table__.c.created_by.default.arg == "admin"


def test_old_sqlite_db_migrates_columns_indexes_and_legacy_batch(tmp_path):
    db.configure(f"sqlite+pysqlite:///{tmp_path / 'old.db'}")
    engine = db.get_engine()
    old_time = "2026-01-02 03:04:05"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE redeem_codes (
                code VARCHAR(35) NOT NULL PRIMARY KEY,
                batch_id VARCHAR(64) NOT NULL,
                note VARCHAR(120),
                created_at DATETIME NOT NULL,
                expires_at DATETIME,
                used_at DATETIME,
                used_by_job_id VARCHAR(64)
            )
            """
        )
        conn.execute(
            text(
                "INSERT INTO redeem_codes (code, batch_id, note, created_at) "
                "VALUES (:code, :batch_id, :note, :created_at)"
            ),
            [
                {"code": "CG-OLD1", "batch_id": "deadbeef", "note": "旧码", "created_at": old_time},
                {"code": "CG-OLD2", "batch_id": "deadbeef", "note": None, "created_at": old_time},
            ],
        )

    db.init_db()
    _assert_schema(engine)
    with db.get_session_factory()() as session:
        rows = session.query(RedeemCode).order_by(RedeemCode.code).all()
        assert [r.code for r in rows] == ["CG-OLD1", "CG-OLD2"]
        assert {r.batch_id for r in rows} == {"legacy"}
        assert all(r.voided_at is None and r.void_reason is None for r in rows)
        # 旧短码按既有迁移作废（过去到期时间），不会作为可用码发放
        assert all(r.expires_at is not None and r.expires_at < utcnow() for r in rows)
        legacy = session.get(RedeemBatch, "legacy")
        assert legacy is not None
        assert legacy.name == "历史导入（M2 前）"
        assert legacy.source == "legacy" and legacy.created_by == "migration"
        assert legacy.created_at.isoformat().startswith("2026-01-02T03:04:05")
        assert legacy.expires_at is None

    # 有效批次下的新码不会被 legacy 归并；重复 init 不改动数据
    now = utcnow()
    with db.get_session_factory()() as session:
        session.add(
            RedeemBatch(
                id="B20261221-AAAAAAAA",
                name="正常批",
                source="manual",
                created_at=now,
                created_by="admin-http",
            )
        )
        session.flush()
        session.add(
            RedeemCode(
                code="CG-" + "A" * 32,
                batch_id="B20261221-AAAAAAAA",
                created_at=now,
                expires_at=now,
            )
        )
        session.commit()

    db.init_db()
    db.init_db()
    _assert_schema(engine)
    with db.get_session_factory()() as session:
        assert session.query(RedeemBatch).count() == 2
        assert session.get(RedeemBatch, "legacy") is not None
        valid = session.get(RedeemCode, "CG-" + "A" * 32)
        assert valid is not None and valid.batch_id == "B20261221-AAAAAAAA"
        assert session.query(RedeemCode).filter_by(batch_id="legacy").count() == 2
