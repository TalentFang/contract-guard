"""ORM 数据模型：用户/令牌、任务、报告、权益、兑换码、配对码、埋点事件。"""

from __future__ import annotations

import datetime as dt
import secrets
import uuid

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> dt.datetime:
    """统一使用无时区的 UTC 时间（SQLite / PostgreSQL 行为一致）。"""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return uuid.uuid4().hex


def new_delete_token() -> str:
    return secrets.token_urlsafe(24)


class User(Base):
    """匿名用户（MVP 不做账号密码/短信登录），Web 与扩展配对后共用同一 user_id。"""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    # 微信小程序 openid（wx-login 用）；未配置微信 appid/secret 时写入 dev:<hash>
    wx_openid: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AuthToken(Base):
    """Web 端与扩展端的 Bearer token；只存 SHA-256 摘要，不存明文。"""

    __tablename__ = "auth_tokens"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="extension")  # web | extension
    name: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    source: Mapped[str] = mapped_column(String(12), default="file")  # file | text
    filename: Mapped[str] = mapped_column(String(255), default="")
    mime: Mapped[str] = mapped_column(String(100), default="application/octet-stream")
    file_path: Mapped[str] = mapped_column(Text, default="")
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    # 扩展上传的 text_payload（{blocks:[...]}）；处理完成后清空，不长期保存合同全文
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    scenario: Mapped[str] = mapped_column(String(20), default="auto")

    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(30), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    engine_mode: Mapped[str | None] = mapped_column(String(30), nullable=True)
    degrade_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)

    delete_token: Mapped[str] = mapped_column(String(64), default=new_delete_token)
    # M2 埋点：随机 128bit track_id（对外暴露的非机密任务关联键，绝不等同 job_id/鉴权）
    analytics_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, default=lambda: secrets.token_hex(16)
    )
    # 匿名统计标识（客户端随机生成，180 天轮换；不存 IP/user_id）
    anon_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    # 追加上传/重跑的版本号：条件更新防止并发覆盖旧结果
    revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    report: Mapped["Report | None"] = relationship(
        back_populates="job", cascade="all, delete-orphan", uselist=False
    )
    entitlements: Mapped[list["Entitlement"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("jobs.id", ondelete="CASCADE"), unique=True, index=True
    )
    findings: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    job: Mapped[Job] = relationship(back_populates="report")


class Entitlement(Base):
    __tablename__ = "entitlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("jobs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(20))  # redeem | mock_payment
    code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    job: Mapped[Job] = relationship(back_populates="entitlements")


class RedeemBatch(Base):
    """兑换码批次（M2 发码管理；与 RedeemCode 逻辑关联，不做 DB 外键以便轻量迁移）。"""

    __tablename__ = "redeem_batches"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(40), default="admin")


class RedeemCode(Base):
    __tablename__ = "redeem_codes"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(32), default=lambda: uuid.uuid4().hex[:8], index=True)
    note: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    used_by_job_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    voided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    void_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)


class PairingCode(Base):
    """Web 生成一次性配对码，扩展凭码换取设备 token（匿名账号绑定）。"""

    __tablename__ = "pairing_codes"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class Event(Base):
    """渠道与转化埋点（不存合同原文、IP、原始 job_id 或 user_id；M2 统一事件协议）。"""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(40), index=True)
    # 历史列：M2 起新事件一律写入 NULL（保留列以兼容旧库/M1 代码）
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    job_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    utm_source: Mapped[str | None] = mapped_column(String(80), nullable=True)
    utm_medium: Mapped[str | None] = mapped_column(String(80), nullable=True)
    utm_campaign: Mapped[str | None] = mapped_column(String(120), nullable=True)
    props: Mapped[dict] = mapped_column(JSON, default=dict)
    # M2 新增（全部可空）：幂等事件 ID、服务端推导来源、匿名标识、任务关联键等
    event_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    source: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    anon_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_ref: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    occurred_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    page_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    referrer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    utm_term: Mapped[str | None] = mapped_column(String(120), nullable=True)
    utm_content: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AuditLog(Base):
    """管理/兑换审计（只追加；不存 token、完整码、合同原文）。"""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_action_created_at", "action", "created_at"),
        Index("ix_audit_logs_batch_id_created_at", "batch_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    actor: Mapped[str] = mapped_column(String(40), default="admin-http")
    batch_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
