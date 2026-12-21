"""FastAPI 入口：健康检查、配对/微信登录、任务上传与查询、解锁、删除、导出、埋点。"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import db
from .config import Settings, get_settings, validate_runtime_settings
from .models import (
    AuthToken,
    Entitlement,
    Event,
    Job,
    PairingCode,
    RedeemCode,
    Report,
    User,
    utcnow,
)
from .parse import IMAGE_EXTS, PDF_EXTS, ParseError, validate_upload_bytes
from .schemas import (
    AdminRedeemCodesRequest,
    EventRequest,
    JobOut,
    PairRequest,
    RedeemRequest,
    ReportOut,
    TextPayload,
    WxLoginRequest,
)
from .services.pipeline import _job_paths, cleanup_expired, process_job
from .services.analytics import (
    cleanup_expired_events,
    normalize_anon_id,
    record_server_event,
)

logger = logging.getLogger(__name__)

WX_CODE2SESSION_URL = "https://api.weixin.qq.com/sns/jscode2session"
LEVEL_TITLES = {"high": "高风险", "medium": "中风险", "low": "低风险"}
# 模拟支付模式下可直接使用的演示兑换码（真实兑换码仍由管理端生成）
MOCK_REDEEM_CODES = {"MOCK-PAY", "MOCK-UNLOCK", "CG-MOCK"}
ACTIVE_JOB_STATUSES = ("queued", "parsing", "reviewing")
# 匿名创建限流用内存计数（key 为 IP 摘要，不保存原始 IP）
_ANON_LOCK = threading.Lock()
_ANON_HITS: dict[str, list[float]] = {}
# 通用单进程内存限流（(bucket, IP 摘要) -> 命中时间戳）；多实例部署需改用共享存储
_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[tuple[str, str], list[float]] = {}
_RATE_LIMITS: dict[str, tuple[int, float]] = {
    "pair": (20, 3600.0),
    "redeem": (30, 3600.0),
    "redeem_fail": (10, 3600.0),
    "job_read": (600, 60.0),
    "export_delete": (60, 3600.0),
    "events": (120, 60.0),
    "admin": (60, 60.0),
}
_RATE_MESSAGE = "请求过于频繁，请稍后再试"
_REDEEM_ERROR = "兑换码无效或已使用"
_PAIR_ERROR = "配对码无效或已使用"


def _rate_limits_from_settings(settings: Settings) -> dict[str, tuple[int, float]]:
    """限流阈值统一来自 config.py（可用环境变量覆盖）。"""
    return {
        # pair-code 生成与 /auth/pair 共用同一 20 次/小时/IP 桶
        "pair": (max(1, settings.rate_limit_pair_per_hour), 3600.0),
        "redeem": (max(1, settings.rate_limit_redeem_per_hour), 3600.0),
        "redeem_fail": (max(1, settings.rate_limit_redeem_fail_per_hour), 3600.0),
        "job_read": (max(1, settings.rate_limit_job_read_per_minute), 60.0),
        # export 与 delete 合计 60 次/小时/IP 共用同一桶
        "export_delete": (max(1, settings.rate_limit_export_delete_per_hour), 3600.0),
        "events": (max(1, settings.rate_limit_events_per_minute), 60.0),
        "admin": (max(1, settings.rate_limit_admin_per_minute), 60.0),
    }


def _authorize_job(job: Job, user: User | None) -> None:
    """统一归属校验：有主任务必须登录且为本人；匿名任务凭不可猜 job_id 访问。"""
    if job.user_id:
        if user is None or user.id != job.user_id:
            raise HTTPException(403, "无权访问该任务")


# ───────────────────────── 启动/关闭 ─────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时建表、建上传目录，并启动过期任务清理线程。"""
    settings = get_settings()
    settings.ensure_dirs()
    db.init_db()
    stop = threading.Event()
    settings.cleanup_interval_seconds > 0 and _start_cleanup_thread(stop, settings)

    yield

    stop.set()


def _start_cleanup_thread(stop: threading.Event, settings: Settings) -> None:
    """后台守护线程：周期性清理过期任务（不阻塞服务退出）。"""

    def _loop() -> None:
        while not stop.wait(max(1, settings.cleanup_interval_seconds)):
            try:
                cleanup_expired(settings)
            except Exception:
                logger.warning("cleanup_expired failed", exc_info=True)
            try:
                cleanup_expired_events(settings)
            except Exception:
                logger.warning("cleanup_expired_events failed", exc_info=True)

    threading.Thread(target=_loop, name="retention-cleanup", daemon=True).start()


def create_app() -> FastAPI:
    settings = get_settings()
    # 生产模式启动自检：配置不合规时拒绝启动（异常信息不含任何密钥值）
    validate_runtime_settings(settings)
    # 限流阈值从配置加载（每次 create_app 刷新，测试可继续覆盖 _RATE_LIMITS）
    _RATE_LIMITS.clear()
    _RATE_LIMITS.update(_rate_limits_from_settings(settings))
    app = FastAPI(title=settings.app_name, version=settings.version, lifespan=lifespan)

    # 仅使用显式配置的来源白名单；为空或 "*" 时不放开任意站点
    origins = [
        o.strip()
        for o in settings.cors_origins.split(",")
        if o.strip() and o.strip() != "*"
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        # 浏览器扩展页面的 Origin 是 chrome-extension://<id>，不在固定列表里，单独放行
        allow_origin_regex=r"^(chrome-extension|moz-extension)://[A-Za-z0-9._-]+$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Accept",
            "X-CG-Anon-Id",
            "X-CG-Session-Id",
            "Authorization",
        ],
    )

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        # 匿名任务凭 job_id 访问：避免 URL 经 Referer 泄露到第三方资源
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith("/api/v1/admin/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    _register_routes(app)
    from .analytics_routes import router as analytics_router

    app.include_router(analytics_router)
    return app


# ───────────────────────── 令牌与鉴权辅助 ─────────────────────────


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _issue_token(session: Session, user_id: str, kind: str = "extension", name: str = "") -> str:
    """生成随机 Bearer token，数据库只存摘要。"""
    token = secrets.token_urlsafe(32)
    session.add(AuthToken(user_id=user_id, token_hash=_hash_token(token), kind=kind, name=name[:80]))
    return token


def _bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    parts = auth.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def _user_from_token(session: Session, token: str) -> User | None:
    row = session.scalar(select(AuthToken).where(AuthToken.token_hash == _hash_token(token)))
    if row is None:
        return None
    user = session.get(User, row.user_id)
    if user is None:
        return None
    row.last_seen_at = utcnow()
    return user


def _optional_user(request: Request, session: Session) -> User | None:
    """可选登录：带了 Bearer 但无效则 401；没带返回 None（匿名可用）。"""
    token = _bearer(request)
    if not token:
        return None
    user = _user_from_token(session, token)
    if user is None:
        raise HTTPException(401, "登录已失效，请重新配对")
    return user


def _get_job(session: Session, job_id: str) -> Job:
    """取任务并检查是否过期；不存在/已过期统一 404。"""
    job = session.get(Job, job_id)
    if job is None or (job.expires_at is not None and job.expires_at <= utcnow()):
        raise HTTPException(404, "任务不存在或已过期")
    return job


def _reset_anonymous_limiter() -> None:
    """清空匿名及通用限流的内存计数（测试用）。"""
    with _ANON_LOCK:
        _ANON_HITS.clear()
    with _RATE_LOCK:
        _RATE_HITS.clear()


def _reset_rate_limiter() -> None:
    """仅清空通用接口限流计数（测试用）。"""
    with _RATE_LOCK:
        _RATE_HITS.clear()


def _is_trusted_proxy(value: str, trusted_config: str) -> bool:
    """判断地址是否属于受信代理（支持精确主机名/字符串、IP、CIDR 网段）。"""
    if not value:
        return False
    value_ip = None
    try:
        value_ip = ipaddress.ip_address(value)
    except ValueError:
        pass
    for raw in trusted_config.split(","):
        token = raw.strip()
        if not token:
            continue
        if value == token:
            return True
        try:
            if "/" in token:
                if value_ip is not None and value_ip in ipaddress.ip_network(token, strict=False):
                    return True
            else:
                token_ip = ipaddress.ip_address(token)
                if value_ip is not None and token_ip == value_ip:
                    return True
        except ValueError:
            continue
    return False


def _client_ip(request: Request, settings: Settings) -> str:
    """取真实客户端 IP：仅当直连来源是受信反代时，按从右到左跳过受信代理解析 XFF。"""
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(peer, settings.trusted_proxies):
        return peer
    forwarded = request.headers.get("x-forwarded-for") or ""
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    chain.append(peer)
    for candidate in reversed(chain):
        if not _is_trusted_proxy(candidate, settings.trusted_proxies):
            return candidate
    return peer


def _rate_key(request: Request, bucket: str) -> tuple[str, str]:
    """按真实客户端 IP 摘要生成限流键（不保存原始 IP，伪造 XFF 无效）。"""
    settings = get_settings()
    host = _client_ip(request, settings)
    return bucket, hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]


def _prune_rate_hits(now: float) -> None:
    stale = [k for k, v in _RATE_HITS.items() if not v or v[-1] <= now - 3600]
    for k in stale:
        _RATE_HITS.pop(k, None)


def _rate_limited(request: Request, bucket: str) -> bool:
    limit, window = _RATE_LIMITS[bucket]
    key = _rate_key(request, bucket)
    now = time.time()
    with _RATE_LOCK:
        _prune_rate_hits(now)
        hits = [t for t in _RATE_HITS.get(key, []) if t > now - window]
        _RATE_HITS[key] = hits
        return len(hits) >= limit


def _enforce_rate_limit(request: Request, bucket: str) -> None:
    """滑动窗口限流：超限返回 429；命中一次即计数。"""
    limit, window = _RATE_LIMITS[bucket]
    key = _rate_key(request, bucket)
    now = time.time()
    with _RATE_LOCK:
        _prune_rate_hits(now)
        hits = [t for t in _RATE_HITS.get(key, []) if t > now - window]
        if len(hits) >= limit:
            retry_after = max(1, int(window - (now - hits[0])) + 1)
            raise HTTPException(429, _RATE_MESSAGE, headers={"Retry-After": str(retry_after)})
        hits.append(now)
        _RATE_HITS[key] = hits


def _record_rate_hit(request: Request, bucket: str) -> None:
    _, window = _RATE_LIMITS[bucket]
    key = _rate_key(request, bucket)
    now = time.time()
    with _RATE_LOCK:
        hits = [t for t in _RATE_HITS.get(key, []) if t > now - window]
        hits.append(now)
        _RATE_HITS[key] = hits


def _enforce_anonymous_rate(settings: Settings, request: Request) -> None:
    """按真实客户端 IP 摘要做小时级匿名限流，并清理过期计数键。"""
    host = _client_ip(request, settings)
    key = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
    now = time.time()
    with _ANON_LOCK:
        # 清理一小时前已无有效计数的 key，避免长期运行内存增长
        stale = [k for k, v in _ANON_HITS.items() if not v or v[-1] <= now - 3600]
        for k in stale:
            _ANON_HITS.pop(k, None)
        hits = [t for t in _ANON_HITS.get(key, []) if t > now - 3600]
        if len(hits) >= max(1, settings.anonymous_jobs_per_hour):
            raise HTTPException(429, "匿名创建任务过于频繁，请登录或稍后再试")
        hits.append(now)
        _ANON_HITS[key] = hits


def _enforce_job_quota(
    session: Session,
    settings: Settings,
    user: User | None,
    exclude_job_id: str | None = None,
) -> None:
    """检查全局/用户活跃任务上限与用户日创建配额；追加时可排除当前任务自身。"""
    active_query = select(func.count(Job.id)).where(Job.status.in_(ACTIVE_JOB_STATUSES))
    if exclude_job_id:
        active_query = active_query.where(Job.id != exclude_job_id)
    active = session.scalar(active_query) or 0
    if active >= settings.max_active_jobs:
        raise HTTPException(429, "系统当前任务较多，请稍后再试")
    if user is None:
        return
    since = utcnow() - dt.timedelta(days=1)
    created = session.scalar(
        select(func.count(Job.id)).where(Job.user_id == user.id, Job.created_at >= since)
    ) or 0
    if created >= settings.jobs_per_user_per_day:
        raise HTTPException(429, "今日创建任务次数已达上限，请明天再试")
    user_active_query = select(func.count(Job.id)).where(
        Job.user_id == user.id, Job.status.in_(ACTIVE_JOB_STATUSES)
    )
    if exclude_job_id:
        user_active_query = user_active_query.where(Job.id != exclude_job_id)
    user_active = session.scalar(user_active_query) or 0
    if user_active >= settings.max_active_jobs_per_user:
        raise HTTPException(429, "您的待处理任务较多，请等待完成后再试")


def _cleanup_paths(paths: list[Path]) -> None:
    """删除已落盘但事务未成功的上传文件。"""
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _job_unlocked(session: Session, job_id: str) -> bool:
    return (
        session.scalar(select(Entitlement).where(Entitlement.job_id == job_id).limit(1))
        is not None
    )


def _build_report(session: Session, job: Job) -> ReportOut | None:
    """按解锁状态组装报告：未解锁只给 1 条高风险全文，其余脱敏占位。"""
    report = session.scalar(select(Report).where(Report.job_id == job.id))
    if report is None:
        return None
    findings = report.findings or []
    unlocked = _job_unlocked(session, job.id)

    # 免费预览挑第一条高风险；没有高风险则给第一条
    free_idx: int | None = None
    for i, f in enumerate(findings):
        if f.get("level") == "high":
            free_idx = i
            break
    if free_idx is None and findings:
        free_idx = 0

    risks = []
    for i, f in enumerate(findings):
        full = unlocked or i == free_idx
        risks.append(
            {
                "id": f.get("id", f"r{i + 1}"),
                "rule_id": f.get("rule_id", "LLM"),
                "level": f.get("level", "medium"),
                "title": f.get("title", "其他风险"),
                "quote": f.get("quote", "") if full else "",
                "page_no": f.get("page_no", 1),
                "reason": f.get("reason", "") if full else "",
                "fix": f.get("fix", "") if full else "",
                "locked": not full,
            }
        )
    summary = report.summary or {
        "total_risks": len(findings),
        "high": sum(1 for f in findings if f.get("level") == "high"),
        "medium": sum(1 for f in findings if f.get("level") == "medium"),
        "low": sum(1 for f in findings if f.get("level") == "low"),
    }
    return ReportOut(summary=summary, unlocked=unlocked, risks=risks)


def _serialize_job(session: Session, job: Job) -> dict:
    report = _build_report(session, job) if job.status == "done" else None
    return {
        "id": job.id,
        "status": job.status,
        "error": job.error,
        "track_id": job.analytics_id,
        "report": report.model_dump() if report else None,
    }


def _report_markdown(job: Job, report: ReportOut | None) -> str:
    """导出 Markdown 报告（未解锁时锁定条目只给标题/等级，不泄露原文）。"""
    lines = ["# 合同避坑审查报告", ""]
    lines.append(f"- 文件名：{job.filename or '未命名'}")
    lines.append(f"- 场景：{job.scenario}")
    lines.append(f"- 生成时间：{job.finished_at.isoformat() if job.finished_at else ''}Z")
    lines.append("")
    if report is None:
        lines.append("报告尚未生成。")
        return "\n".join(lines)
    s = report.summary
    lines.append(f"共发现 {s.total_risks} 条风险：高风险 {s.high}、中风险 {s.medium}、低风险 {s.low}。")
    lines.append("")
    for r in report.risks:
        level = LEVEL_TITLES.get(r.level, r.level)
        lines.append(f"## [{r.id}] {r.title}（{level}，第 {r.page_no} 页）")
        lines.append("")
        if r.locked:
            lines.append("> 付费解锁后查看原文、原因与修改建议。")
        else:
            if r.quote:
                lines.append(f"- 原文：「{r.quote}」")
            if r.reason:
                lines.append(f"- 风险说明：{r.reason}")
            if r.fix:
                lines.append(f"- 修改建议：{r.fix}")
        lines.append("")
    lines.append("---")
    lines.append("本报告由规则库 + 模型生成，仅供参考，不构成正式法律意见。")
    return "\n".join(lines)


# ───────────────────────── 路由 ─────────────────────────


def _register_routes(app: FastAPI) -> None:

    @app.get("/api/v1/health")
    def health() -> dict:
        return {"ok": True}

    # ── 配对：Web 生成一次性配对码，扩展凭码换 token ──

    @app.post("/api/v1/auth/pair-code")
    def create_pair_code(request: Request, session: Session = Depends(db.get_db)) -> dict:
        settings = get_settings()
        _enforce_rate_limit(request, "pair")
        user = _optional_user(request, session)
        extra: dict = {}
        if user is None:
            # 匿名 Web 用户：首次生成配对码时创建，并返回 Web token 以便后续带 token
            user = User()
            session.add(user)
            session.flush()
            extra = {"token": _issue_token(session, user.id, kind="web"), "user_id": user.id}
        else:
            # 已登录用户沿用同一 user_id，同时下发本用户新的有效 web token
            # （Web 端每次点「生成配对码」都期望拿到 token；旧 token 继续有效不破坏现有会话）
            extra = {
                "token": _issue_token(session, user.id, kind="web"),
                "user_id": user.id,
            }

        # 128bit 随机配对码（32 位 hex）
        code = secrets.token_hex(16).upper()
        for _ in range(5):
            if session.get(PairingCode, code) is None:
                break
            code = secrets.token_hex(16).upper()
        expires_at = utcnow() + dt.timedelta(seconds=settings.pairing_code_ttl_seconds)
        session.add(PairingCode(code=code, user_id=user.id, expires_at=expires_at))
        session.commit()
        return {"code": code, "expires_at": expires_at.isoformat() + "Z", **extra}

    @app.post("/api/v1/auth/pair")
    def pair(
        body: PairRequest, request: Request, session: Session = Depends(db.get_db)
    ) -> dict:
        _enforce_rate_limit(request, "pair")
        code = body.code.strip().upper()
        now = utcnow()
        # 直接条件更新原子占用：并发兑换同一个码只有一个成功，避免先读后写竞态
        claimed = session.execute(
            update(PairingCode)
            .where(
                PairingCode.code == code,
                PairingCode.used_at.is_(None),
                PairingCode.expires_at > now,
            )
            .values(used_at=now)
        )
        if claimed.rowcount == 1:
            row = session.get(PairingCode, code)
            if row is None:
                session.rollback()
                raise HTTPException(400, _PAIR_ERROR)
            token = _issue_token(session, row.user_id, kind="extension")
            session.commit()
            return {"token": token, "user_id": row.user_id}

        # 无效/已用/过期统一回滚并返回同一错误，避免枚举有效配对码
        session.rollback()
        raise HTTPException(400, _PAIR_ERROR)

    # ── 微信小程序登录 ──

    def _wx_openid_for_code(code: str, settings: Settings) -> str:
        """用微信 code 换 openid；未配置 WX_APPID/WX_SECRET 时走 dev 回落。"""
        if not (settings.wx_appid and settings.wx_secret):
            # 未配置微信密钥时默认拒绝，仅显式开启 DEV_AUTH_ENABLED 的本地环境允许回落
            if not settings.dev_auth_enabled:
                raise HTTPException(503, "微信登录未配置")
            return "dev:" + hashlib.sha256(code.encode("utf-8")).hexdigest()[:24]
        try:
            resp = httpx.get(
                WX_CODE2SESSION_URL,
                params={
                    "appid": settings.wx_appid,
                    "secret": settings.wx_secret,
                    "js_code": code,
                    "grant_type": "authorization_code",
                },
                timeout=10.0,
            )
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("wx code2session request failed: %s", type(exc).__name__)
            raise HTTPException(502, "微信登录服务暂不可用，请稍后重试") from exc
        openid = data.get("openid") if isinstance(data, dict) else None
        if not openid:
            errcode = data.get("errcode") if isinstance(data, dict) else "?"
            logger.warning("wx code2session failed errcode=%s", errcode)
            raise HTTPException(400, "微信授权失败，请重试")
        return str(openid)

    @app.post("/api/v1/auth/wx-login")
    def wx_login(body: WxLoginRequest, session: Session = Depends(db.get_db)) -> dict:
        settings = get_settings()
        code = body.code.strip()
        if not code:
            raise HTTPException(400, "缺少微信登录 code")
        openid = _wx_openid_for_code(code, settings)
        user = session.scalar(select(User).where(User.wx_openid == openid))
        if user is None:
            user = User(wx_openid=openid)
            session.add(user)
            session.flush()
        token = _issue_token(session, user.id, kind="miniapp")
        session.commit()
        return {"token": token, "user_id": user.id}

    # ── 创建审查任务 ──

    @app.post("/api/v1/jobs", status_code=202)
    async def create_job(
        background_tasks: BackgroundTasks,
        request: Request,
        text_payload: str | None = Form(default=None),
        scenario: str | None = Form(default=None),
        job_id: str | None = Form(default=None),
        files: list[UploadFile] | None = File(default=None, alias="file"),
        session: Session = Depends(db.get_db),
    ) -> dict:
        settings = get_settings()
        user = _optional_user(request, session)
        anon_hdr = normalize_anon_id(request.headers.get("x-cg-anon-id"))
        session_hdr = normalize_anon_id(request.headers.get("x-cg-session-id"))
        has_text = bool(text_payload and text_payload.strip())
        uploads = [f for f in (files or []) if f is not None]
        append_mode = bool(job_id and job_id.strip()) and not has_text
        if append_mode and not uploads:
            raise HTTPException(400, "追加文件需要上传 file")
        if not has_text and not uploads:
            raise HTTPException(400, "请提供 text_payload 或上传 file")
        if job_id and has_text:
            raise HTTPException(400, "追加文件时不能同时传 text_payload")

        # 先做输入与文件校验，避免配额/限流被非法请求消耗
        parsed_payload: TextPayload | None = None
        upload_data: list[tuple[str, str, bytes]] = []
        total_size = 0
        if has_text:
            try:
                payload_raw = json.loads(text_payload or "")
            except ValueError as exc:
                raise HTTPException(400, "text_payload 不是合法 JSON") from exc
            try:
                parsed_payload = TextPayload.model_validate(payload_raw)
            except Exception as exc:
                raise HTTPException(
                    400, "text_payload 格式不正确，需要 {blocks:[{page_no,text}],filename}"
                ) from exc
            if not parsed_payload.blocks:
                raise HTTPException(400, "text_payload 中没有文本内容")
            if len(parsed_payload.blocks) > settings.max_pages:
                raise HTTPException(400, f"合同页数超过上限（最多 {settings.max_pages} 页）")
            if any(len(b.text) > settings.max_block_chars for b in parsed_payload.blocks):
                raise HTTPException(
                    400, f"text_payload 单个文本块不能超过 {settings.max_block_chars} 字符"
                )
            total_chars = sum(len(b.text) for b in parsed_payload.blocks)
            if total_chars > settings.max_text_chars:
                raise HTTPException(
                    400, f"text_payload 总文本不能超过 {settings.max_text_chars} 字符"
                )
        else:
            if len(uploads) > settings.max_upload_files:
                raise HTTPException(400, f"单次最多上传 {settings.max_upload_files} 个文件")
            per_file_limit = settings.max_upload_mb * 1024 * 1024
            total_limit = settings.max_total_upload_mb * 1024 * 1024
            for up in uploads:
                original = Path(up.filename or "upload.pdf").name
                ext = Path(original).suffix.lower()
                if ext not in PDF_EXTS | IMAGE_EXTS:
                    raise HTTPException(400, "仅支持 PDF、JPG、PNG、WEBP 格式的文件")
                # 分块读取并实时校验，累计超限立即中止，避免全部读入内存
                chunks: list[bytes] = []
                file_size = 0
                while True:
                    chunk = await up.read(1024 * 1024)
                    if not chunk:
                        break
                    file_size += len(chunk)
                    if file_size > per_file_limit:
                        raise HTTPException(
                            400, f"单个文件不能超过 {settings.max_upload_mb} MB"
                        )
                    if total_size + file_size > total_limit:
                        raise HTTPException(
                            400,
                            f"单个任务文件总大小不能超过 {settings.max_total_upload_mb} MB",
                        )
                    chunks.append(chunk)
                if not chunks:
                    raise HTTPException(400, "上传文件为空")
                data = b"".join(chunks)
                # P1-1：magic bytes / 图片头校验 + 像素上限（防伪装扩展名与解压炸弹）
                try:
                    validate_upload_bytes(data, ext, settings.max_image_pixels)
                except ParseError as exc:
                    raise HTTPException(400, str(exc)) from exc
                total_size += file_size
                upload_data.append((original, ext, data))

        expected_revision = 0
        if append_mode:
            job = _get_job(session, (job_id or "").strip())
            _authorize_job(job, user)
            if job.source != "file":
                raise HTTPException(400, "仅支持向已上传文件的任务追加文件")
            if job.status in {"parsing", "reviewing"}:
                raise HTTPException(409, "任务正在处理，请稍后再追加文件")
            existing_paths = [str(p) for p in _job_paths(job)]
            if len(existing_paths) + len(upload_data) > settings.max_upload_files:
                raise HTTPException(400, f"单任务最多上传 {settings.max_upload_files} 个文件")
            if (job.file_size or 0) + total_size > settings.max_total_upload_mb * 1024 * 1024:
                raise HTTPException(
                    400, f"单个任务文件总大小不能超过 {settings.max_total_upload_mb} MB"
                )
            # 追加同样计入匿名小时限流与账户配额，防止借追加绕过成本控制
            if user is None:
                _enforce_anonymous_rate(settings, request)
            _enforce_job_quota(session, settings, user, exclude_job_id=job.id)
            expected_revision = job.revision
        else:
            if total_size > settings.max_total_upload_mb * 1024 * 1024:
                raise HTTPException(
                    400, f"单个任务文件总大小不能超过 {settings.max_total_upload_mb} MB"
                )
            if user is None:
                _enforce_anonymous_rate(settings, request)
            _enforce_job_quota(session, settings, user)
            job = Job(
                user_id=user.id if user else "",
                scenario=(((scenario or "auto").strip() or "auto")[:20]),
                revision=0,
                anon_id=anon_hdr,
                session_id=session_hdr,
                expires_at=utcnow() + dt.timedelta(days=settings.retention_days),
            )
            session.add(job)
            session.flush()
            existing_paths = []

        saved_paths: list[Path] = []
        try:
            # 先落盘为随机唯一文件名，并发追加不会互相覆盖
            if upload_data:
                settings.ensure_dirs()
                for _original, ext, data in upload_data:
                    dest = settings.upload_dir / f"{job.id}_{secrets.token_hex(8)}{ext}"
                    with dest.open("xb") as fh:
                        fh.write(data)
                    saved_paths.append(dest)

            if has_text:
                job.source = "text"
                job.filename = (
                    (parsed_payload.filename if parsed_payload else None) or "contract.txt"
                )[:255]
                job.payload = parsed_payload.model_dump() if parsed_payload else None
                session.commit()
            elif append_mode:
                # 条件更新：任务被并发处理或被其他追加改动时拒绝，防止旧结果覆盖新文件
                updated = session.execute(
                    update(Job)
                    .where(
                        Job.id == job.id,
                        Job.revision == expected_revision,
                        Job.status.notin_(("parsing", "reviewing")),
                    )
                    .values(
                        source="file",
                        file_path=json.dumps(
                            existing_paths + [str(p) for p in saved_paths],
                            ensure_ascii=False,
                        ),
                        file_size=(job.file_size or 0) + total_size,
                        status="queued",
                        stage="queued",
                        progress=0,
                        error=None,
                        engine_mode=None,
                        degrade_reason=None,
                        started_at=None,
                        finished_at=None,
                        payload=None,
                        revision=expected_revision + 1,
                        anon_id=job.anon_id or anon_hdr,
                        session_id=job.session_id or session_hdr,
                        expires_at=utcnow() + dt.timedelta(days=settings.retention_days),
                    )
                )
                if updated.rowcount != 1:
                    raise HTTPException(409, "任务状态已变化，请刷新后重试")
                # 清掉旧报告，避免追加后短暂读到过期结果
                session.execute(delete(Report).where(Report.job_id == job.id))
                session.commit()
            else:
                job.source = "file"
                job.file_path = json.dumps(
                    [str(p) for p in saved_paths], ensure_ascii=False
                )
                job.filename = (upload_data[0][0] if upload_data else "upload")[:255]
                first_upload = uploads[0] if uploads else None
                job.mime = (
                    first_upload.content_type
                    if first_upload is not None and first_upload.content_type
                    else "application/octet-stream"
                )
                job.file_size = total_size
                session.commit()
        except HTTPException:
            session.rollback()
            _cleanup_paths(saved_paths)
            raise
        except Exception:
            session.rollback()
            _cleanup_paths(saved_paths)
            raise

        # 服务端权威事件 upload_success（幂等，失败不影响主流程）
        try:
            record_server_event(session, job, "upload_success")
            session.commit()
        except Exception:  # noqa: BLE001
            session.rollback()
            logger.warning("upload_success event skipped", exc_info=False)

        if settings.worker_inline:
            background_tasks.add_task(process_job, job.id)
        return {"job_id": job.id, "status": "queued", "track_id": job.analytics_id}

    # ── 查询任务/报告 ──

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str, request: Request, session: Session = Depends(db.get_db)) -> dict:
        _enforce_rate_limit(request, "job_read")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user)
        return _serialize_job(session, job)

    # ── 兑换码解锁 ──

    @app.post("/api/v1/jobs/{job_id}/redeem")
    def redeem_job(
        job_id: str,
        body: RedeemRequest,
        request: Request,
        session: Session = Depends(db.get_db),
    ) -> dict:
        settings = get_settings()
        _enforce_rate_limit(request, "redeem")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user)
        if _job_unlocked(session, job.id):
            return {"unlocked": True}
        # 兑换失败次数限制（防暴力枚举）；达到上限后即使后续提交正确码也先冷却
        if _rate_limited(request, "redeem_fail"):
            raise HTTPException(429, _RATE_MESSAGE)
        code = body.code.strip().upper()
        # 演示/模拟支付兑换码：仅在显式开启 ALLOW_MOCK_PAYMENT 的本地/测试环境可用
        if settings.allow_mock_payment and code in MOCK_REDEEM_CODES:
            session.add(Entitlement(job_id=job.id, kind="mock_payment", code=code))
            session.commit()
            try:
                record_server_event(session, job, "unlock")
                session.commit()
            except Exception:  # noqa: BLE001
                session.rollback()
            return {"unlocked": True}
        now = utcnow()
        # 直接条件更新原子占用：UPDATE ... WHERE used_at IS NULL，查 rowcount 防并发双花
        claimed = session.execute(
            update(RedeemCode)
            .where(
                RedeemCode.code == code,
                RedeemCode.used_at.is_(None),
                or_(RedeemCode.expires_at.is_(None), RedeemCode.expires_at > now),
            )
            .values(used_at=now, used_by_job_id=job.id)
        )
        if claimed.rowcount == 1:
            session.add(Entitlement(job_id=job.id, kind="redeem", code=code))
            session.commit()
            try:
                record_server_event(session, job, "unlock")
                session.commit()
            except Exception:  # noqa: BLE001
                session.rollback()
            return {"unlocked": True}

        # 无效/已用/过期/不存在统一 400 文案，避免枚举兑换码；失败计入限流
        session.rollback()
        row = session.get(RedeemCode, code)
        if row is not None and row.used_at is not None:
            if row.used_by_job_id == job.id and _job_unlocked(session, job.id):
                return {"unlocked": True}
        _record_rate_hit(request, "redeem_fail")
        raise HTTPException(400, _REDEEM_ERROR)

    # ── 删除任务 ──

    @app.delete("/api/v1/jobs/{job_id}")
    def delete_job(
        job_id: str, request: Request, session: Session = Depends(db.get_db)
    ) -> dict:
        _enforce_rate_limit(request, "export_delete")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user)
        paths = _job_paths(job)
        if job.analytics_id:
            from .services.analytics import scrub_event_refs

            scrub_event_refs(session, [job.analytics_id])
        session.delete(job)
        session.commit()
        _cleanup_paths(paths)
        return {"deleted": True}

    # ── 导出 Markdown（可选，遵守锁定规则） ──

    @app.get("/api/v1/jobs/{job_id}/export")
    def export_job(
        job_id: str,
        request: Request,
        format: str = Query(default="md"),
        session: Session = Depends(db.get_db),
    ) -> PlainTextResponse:
        if format.lower() != "md":
            raise HTTPException(400, "目前仅支持导出 md 格式")
        _enforce_rate_limit(request, "export_delete")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user)
        if job.status != "done":
            raise HTTPException(409, "报告尚未生成完成")
        report = _build_report(session, job)
        md = _report_markdown(job, report)
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="report-{job.id[:8]}.md"'},
        )

    # ── 埋点（M2 统一协议见 app/analytics_routes.py，已通过 include_router 接入） ──

    # ── 管理端：批量生成兑换码 ──

    @app.post("/api/v1/admin/redeem-codes")
    def create_redeem_codes(
        body: AdminRedeemCodesRequest,
        x_admin_token: str = Header(default=""),
        session: Session = Depends(db.get_db),
    ) -> dict:
        settings = get_settings()
        if not settings.admin_token:
            raise HTTPException(503, "管理端未配置 ADMIN_TOKEN")
        if not x_admin_token or not secrets.compare_digest(x_admin_token, settings.admin_token):
            raise HTTPException(401, "管理口令不正确")
        expires_at = (
            utcnow() + dt.timedelta(days=body.expires_days) if body.expires_days else None
        )
        codes: list[str] = []
        for _ in range(body.count):
            # 128bit 兑换码（CG- + 32 位 hex），唯一性检查 + 唯一约束重试兜底
            created = False
            for _try in range(10):
                code = "CG-" + secrets.token_hex(16).upper()
                if session.get(RedeemCode, code) is not None:
                    continue
                try:
                    with session.begin_nested():
                        session.add(
                            RedeemCode(code=code, note=body.note, expires_at=expires_at)
                        )
                        session.flush()
                    created = True
                    break
                except IntegrityError:
                    continue
            if not created:
                session.rollback()
                raise HTTPException(500, "兑换码生成失败，请稍后重试")
            codes.append(code)
        session.commit()
        return {"codes": codes}

    # ── 模拟支付（演示解锁，MVP 无真实支付通道） ──

    @app.post("/api/v1/jobs/{job_id}/mock-pay")
    def mock_pay(
        job_id: str, request: Request, session: Session = Depends(db.get_db)
    ) -> dict:
        settings = get_settings()
        if not settings.allow_mock_payment:
            raise HTTPException(403, "未开启模拟支付")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user)
        if not _job_unlocked(session, job.id):
            session.add(Entitlement(job_id=job.id, kind="mock_payment"))
            session.commit()
            try:
                record_server_event(session, job, "unlock")
                session.commit()
            except Exception:  # noqa: BLE001
                session.rollback()
        return {"unlocked": True}


app = create_app()
