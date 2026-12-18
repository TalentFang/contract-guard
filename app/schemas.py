"""API 请求/响应 Pydantic 模型（与 contract-guard-web/API.md 契约一致）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class TextBlock(BaseModel):
    """扩展本地抽出的文本块（按页）。"""

    page_no: int = Field(ge=1)
    text: str


class TextPayload(BaseModel):
    """扩展 text_payload 的 JSON 结构。"""

    blocks: list[TextBlock]
    filename: str = ""


class PairRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class WxLoginRequest(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class RedeemRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class EventRequest(BaseModel):
    """渠道/转化埋点（不存合同原文与 IP）。"""

    name: str = Field(min_length=1, max_length=40)
    utm_source: str | None = Field(default=None, max_length=80)
    utm_medium: str | None = Field(default=None, max_length=80)
    utm_campaign: str | None = Field(default=None, max_length=120)
    job_id: str | None = Field(default=None, max_length=32)
    props: dict[str, Any] = Field(default_factory=dict)


class AdminRedeemCodesRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=200)
    note: str | None = Field(default=None, max_length=120)
    expires_days: int | None = Field(default=None, ge=1, le=365)


class RiskOut(BaseModel):
    """报告中的单条风险（锁定项 quote/reason/fix 为空串）。"""

    id: str
    rule_id: str
    level: str  # high | medium | low
    title: str
    quote: str
    page_no: int
    reason: str
    fix: str
    locked: bool = False


class ReportSummary(BaseModel):
    total_risks: int
    high: int
    medium: int
    low: int


class ReportOut(BaseModel):
    summary: ReportSummary
    unlocked: bool
    risks: list[RiskOut]


class JobOut(BaseModel):
    id: str
    status: str  # queued | parsing | reviewing | done | failed
    error: str | None = None
    report: ReportOut | None = None
