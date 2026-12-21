"""管理员 analytics 查询审计（脱敏）：仅记录动作、查询参数与口令摘要，不存明文口令/IP。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
from typing import Any

from sqlalchemy import DateTime, Integer, String, Text, delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base
from .models import utcnow

logger = logging.getLogger(__name__)


class AnalyticsAuditLog(Base):
    __tablename__ = "analytics_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    actor_hash: Mapped[str] = mapped_column(String(32), default="")
    params: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


def actor_hash(token: str) -> str:
    # 128bit 摘要（32 hex），列宽 String(32)；不存明文口令
    return hashlib.sha256(("analytics-admin:" + token).encode("utf-8")).hexdigest()[:32]


def record_admin_query(
    session: Session,
    *,
    action: str,
    token: str,
    params: dict[str, Any],
) -> bool:
    """写入审计记录；失败记录异常类型并返回 False（调用方应失败关闭，不静默放行查询）。"""
    try:
        row = AnalyticsAuditLog(
            action=action,
            actor_hash=actor_hash(token or ""),
            params=json.dumps(params, ensure_ascii=False, sort_keys=True)[:2000],
        )
        session.add(row)
        session.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("analytics audit write failed: %s", type(exc).__name__)
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def cleanup_expired_audits(settings=None) -> int:
    """清理超过 AUDIT_RETENTION_DAYS 的 analytics 查询审计，幂等分批。"""
    from . import db
    from .config import get_settings

    settings = settings or get_settings()
    factory = db.get_session_factory()
    cutoff = utcnow() - dt.timedelta(days=max(1, settings.audit_retention_days))
    removed = 0
    while True:
        try:
            with factory() as session:
                ids = [
                    row[0]
                    for row in session.query(AnalyticsAuditLog.id)
                    .filter(AnalyticsAuditLog.created_at < cutoff)
                    .order_by(AnalyticsAuditLog.id.asc())
                    .limit(500)
                    .all()
                ]
                if not ids:
                    break
                session.execute(delete(AnalyticsAuditLog).where(AnalyticsAuditLog.id.in_(ids)))
                session.commit()
                removed += len(ids)
        except OperationalError:
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning("cleanup_expired_audits failed: %s", type(exc).__name__)
            break
    return removed
