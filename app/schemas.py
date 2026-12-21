"""API 请求/响应 Pydantic 模型（与 contract-guard-web/API.md 契约一致）。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, field_validator


class TextBlock(BaseModel):
    """扩展本地抽出的文本块（按页）。"""

    page_no: int = Field(ge=1)
    text: str


class TextPayload(BaseModel):
    """扩展 text_payload 的 JSON 结构。"""

    blocks: list[TextBlock]
    filename: str = ""


class PairRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class WxLoginRequest(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class RedeemRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


MAX_EVENT_PROP_KEYS = 10
MAX_EVENT_PROPS_BYTES = 1024


class EventRequest(BaseModel):
    """渠道/转化埋点（不存合同原文与 IP）；props 限制键数、值类型与体积。"""

    name: str = Field(min_length=1, max_length=40)
    utm_source: str | None = Field(default=None, max_length=80)
    utm_medium: str | None = Field(default=None, max_length=80)
    utm_campaign: str | None = Field(default=None, max_length=120)
    job_id: str | None = Field(default=None, max_length=32)
    props: dict[str, Any] = Field(default_factory=dict)

    @field_validator("props")
    @classmethod
    def _limit_props(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > MAX_EVENT_PROP_KEYS:
            raise ValueError(f"props 最多 {MAX_EVENT_PROP_KEYS} 个键")
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 40:
                raise ValueError("props 键名必须是不超过 40 字符的字符串")
            if isinstance(item, (dict, list, tuple, set)):
                raise ValueError("props 值仅支持字符串、数字、布尔值或 null")
            if isinstance(item, str) and len(item) > 200:
                raise ValueError("props 字符串值不能超过 200 字符")
        size = len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
        if size > MAX_EVENT_PROPS_BYTES:
            raise ValueError(f"props 序列化后不能超过 {MAX_EVENT_PROPS_BYTES} 字节")
        return value


class AdminRedeemCodesRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=200)
    note: str | None = Field(default=None, max_length=120)
    expires_days: int | None = Field(default=None, ge=1, le=365)
    batch_name: str | None = Field(default=None, max_length=80)
    batch_note: str | None = Field(default=None, max_length=200)
    source: str | None = Field(default=None, max_length=40)


class AdminVoidBatchRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=120)


class AdminVoidCodesRequest(BaseModel):
    codes: list[str] = Field(default_factory=list, max_length=100)
    reason: str | None = Field(default=None, max_length=120)

    @field_validator("codes")
    @classmethod
    def _normalize_codes(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in value:
            code = (raw or "").strip().upper()
            if not code or len(code) > 64:
                raise ValueError("兑换码格式不正确")
            normalized.append(code)
        return normalized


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
