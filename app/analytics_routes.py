"""M2 埋点路由：统一事件协议 /api/v1/events 与管理员漏斗/留存查询。

独立模块以降低与 A 线（admin）在 main.py 的合并冲突；仅通过 main.create_app
include_router 接入，并复用 main 的限流/令牌辅助（惰性导入避免循环依赖）。
"""

from __future__ import annotations

import datetime as dt
import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from . import db
from .config import get_settings
from .analytics_audit import record_admin_query
from .models import utcnow
from .services import analytics as analytics_service

router = APIRouter()


def _main():
    from . import main as main_mod

    return main_mod


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """在读取前检查 Content-Length，并流式累计读取；超限立即 413（不完整缓冲 body）。"""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_len = int(declared)
        except ValueError:
            raise HTTPException(400, "Content-Length 不合法")
        if declared_len < 0:
            raise HTTPException(400, "Content-Length 不合法")
        if declared_len > limit:
            raise HTTPException(413, "事件请求体过大")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, "事件请求体过大")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/api/v1/events", status_code=202)
async def record_event(request: Request, session: Session = Depends(db.get_db)):
    """统一事件协议：核心契约错误 400/413/429，其余恒 202（含忽略/去重）。"""
    main_mod = _main()
    settings = get_settings()
    main_mod._enforce_rate_limit(request, "events")
    raw_body = await _read_limited_body(request, settings.events_max_body_bytes)
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400, "请求体不是合法 JSON")
    try:
        parsed = analytics_service.validate_client_payload(body)
    except analytics_service.ClientEventValidationError as exc:
        raise HTTPException(400, str(exc)) from exc
    user_id = analytics_service.resolve_optional_user(session, request, main_mod)
    stored, ignored = analytics_service.store_client_event(
        session, request, settings, parsed, user_id
    )
    payload: dict = {"ok": True}
    if ignored:
        payload["ignored"] = True
    return JSONResponse(payload, status_code=202)


def _require_admin(request: Request) -> None:
    main_mod = _main()
    settings = get_settings()
    main_mod._enforce_rate_limit(request, "admin")
    if not settings.admin_token:
        raise HTTPException(503, "管理端未配置 ADMIN_TOKEN")
    token = request.headers.get("x-admin-token") or ""
    # 字节常量时间比较：非 ASCII header 不会触发 TypeError/500
    if not token or not secrets.compare_digest(
        token.encode("utf-8"), settings.admin_token.encode("utf-8")
    ):
        raise HTTPException(401, "管理口令不正确")


def _filters(request: Request) -> dict[str, str | None]:
    params = request.query_params
    out: dict[str, str | None] = {}
    for key in ("source", "utm_source", "utm_medium", "utm_campaign"):
        value = (params.get(key) or "").strip() or None
        if value is not None and len(value) > 120:
            raise HTTPException(400, f"{key} 过长")
        out[key] = value
    if out["source"] and out["source"] not in analytics_service.SOURCE_VALUES:
        raise HTTPException(400, "source 取值不合法")
    return out


def _date_range(request: Request) -> tuple[dt.date, dt.date]:
    params = request.query_params
    today = utcnow().date()
    try:
        date_from = analytics_service.parse_date(params.get("date_from"), today - dt.timedelta(days=6))
        date_to = analytics_service.parse_date(params.get("date_to"), today)
    except analytics_service.AnalyticsQueryError as exc:
        raise HTTPException(400, str(exc)) from exc
    return date_from, date_to


@router.get("/api/v1/admin/analytics/funnel")
def admin_funnel(request: Request, session: Session = Depends(db.get_db)) -> dict:
    _require_admin(request)
    settings = get_settings()
    date_from, date_to = _date_range(request)
    params = request.query_params
    try:
        window_days = int(params.get("window_days") or settings.analytics_funnel_window_days)
    except ValueError:
        raise HTTPException(400, "window_days 必须为整数")
    if window_days < 1 or window_days > 30:
        raise HTTPException(400, "window_days 允许范围 1..30")
    daily = (params.get("daily") or "").strip().lower() in {"1", "true", "yes"}
    filters = _filters(request)
    try:
        result = analytics_service.query_funnel(
            session,
            date_from=date_from,
            date_to=date_to,
            window_days=window_days,
            min_cohort=settings.analytics_min_cohort_size,
            filters=filters,
            daily=daily,
        )
    except analytics_service.AnalyticsQueryError as exc:
        raise HTTPException(400, str(exc)) from exc
    audited = record_admin_query(
        session,
        action="analytics.funnel",
        token=request.headers.get("x-admin-token") or "",
        params={
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "window_days": window_days,
            "daily": daily,
            **{k: v for k, v in filters.items() if v},
        },
    )
    if not audited:
        raise HTTPException(503, "审计写入失败，查询已拒绝")
    return result


@router.get("/api/v1/admin/analytics/summary")
def admin_summary(request: Request, session: Session = Depends(db.get_db)) -> dict:
    _require_admin(request)
    settings = get_settings()
    date_from, date_to = _date_range(request)
    filters = _filters(request)
    try:
        result = analytics_service.query_summary(
            session,
            date_from=date_from,
            date_to=date_to,
            min_cohort=settings.analytics_min_cohort_size,
            filters=filters,
        )
    except analytics_service.AnalyticsQueryError as exc:
        raise HTTPException(400, str(exc)) from exc
    audited = record_admin_query(
        session,
        action="analytics.summary",
        token=request.headers.get("x-admin-token") or "",
        params={
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            **{k: v for k, v in filters.items() if v},
        },
    )
    if not audited:
        raise HTTPException(503, "审计写入失败，查询已拒绝")
    return result
