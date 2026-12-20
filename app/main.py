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
from .config import Settings, get_settings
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
from .parse import IMAGE_EXTS, PDF_EXTS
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

logger = logging.getLogger(__name__)

WX_CODE2SESSION_URL = "https://api.weixin.qq.com/sns/jscode2session"
LEVEL_TITLES = {"high": "高风险", "medium": "中风险", "low": "低风险"}
# 模拟支付模式下可直接使用的演示兑换码（真实兑换码仍由管理端生成）
MOCK_REDEEM_CODES = {"MOCK-PAY", "MOCK-UNLOCK", "CG-MOCK"}
ACTIVE_JOB_STATUSES = ("queued", "parsing", "reviewing")
# 限流用内存滑动窗口计数（key 为 IP 摘要/任务标识，不保存原始 IP）
_ANON_LOCK = threading.Lock()
_ANON_HITS: dict[str, list[float]] = {}
_REDEEM_LOCK = threading.Lock()
_REDEEM_HITS: dict[str, list[float]] = {}
_EVENT_LOCK = threading.Lock()
_EVENT_HITS: dict[str, list[float]] = {}


def _job_token_valid(job: Job, request: Request | None) -> bool:
    if request is None or not job.access_token_hash:
        return False
    token = (request.headers.get("x-job-token") or "").strip()
    if not token:
        return False
    return secrets.compare_digest(_hash_token(token), job.access_token_hash)


def _authorize_job(job: Job, user: User | None, request: Request | None = None) -> None:
    """统一归属校验：有主任务必须登录且为本人；匿名任务必须携带只读 X-Job-Token。"""
    if job.user_id:
        if user is None or user.id != job.user_id:
            raise HTTPException(403, "无权访问该任务")
        return
    if not _job_token_valid(job, request):
        raise HTTPException(403, "无权访问该任务")


# ───────────────────────── 启动/关闭 ─────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时建表、建上传目录，并启动过期任务清理线程。"""
    settings = get_settings()
    settings.validate_for_startup()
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

    threading.Thread(target=_loop, name="retention-cleanup", daemon=True).start()


def create_app() -> FastAPI:
    settings = get_settings()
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
        allow_methods=["*"],
        allow_headers=["*"],
    )

    _register_routes(app)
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
    """清空全部内存限流计数（测试用）。"""
    with _ANON_LOCK:
        _ANON_HITS.clear()
    with _REDEEM_LOCK:
        _REDEEM_HITS.clear()
    with _EVENT_LOCK:
        _EVENT_HITS.clear()


def _ip_hash_key(settings: Settings, request: Request) -> str:
    host = _client_ip(request, settings)
    return hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]


def _hit_window(
    lock: threading.Lock,
    hits_map: dict[str, list[float]],
    key: str,
    limit: int,
    window_seconds: float,
    message: str,
) -> None:
    """滑动窗口限流：超限抛 429，同时清理过期键避免内存增长。"""
    now = time.time()
    with lock:
        stale = [
            k for k, v in hits_map.items() if not v or v[-1] <= now - window_seconds
        ]
        for k in stale:
            hits_map.pop(k, None)
        hits = [t for t in hits_map.get(key, []) if t > now - window_seconds]
        if len(hits) >= max(1, limit):
            raise HTTPException(429, message)
        hits.append(now)
        hits_map[key] = hits


def _enforce_redeem_rate(settings: Settings, request: Request, job_id: str) -> None:
    """兑换尝试限流：每 IP 每小时 10 次，并额外按任务维度限制 10 次/小时。"""
    ip_key = "ip:" + _ip_hash_key(settings, request)
    job_key = "job:" + job_id
    message = "兑换尝试过于频繁，请稍后再试"
    with _REDEEM_LOCK:
        now = time.time()
        window = 3600.0
        stale = [k for k, v in _REDEEM_HITS.items() if not v or v[-1] <= now - window]
        for k in stale:
            _REDEEM_HITS.pop(k, None)
        ip_hits = [t for t in _REDEEM_HITS.get(ip_key, []) if t > now - window]
        job_hits = [t for t in _REDEEM_HITS.get(job_key, []) if t > now - window]
        limit = max(1, settings.redeem_attempts_per_hour)
        if len(ip_hits) >= limit or len(job_hits) >= limit:
            raise HTTPException(429, message)
        ip_hits.append(now)
        job_hits.append(now)
        _REDEEM_HITS[ip_key] = ip_hits
        _REDEEM_HITS[job_key] = job_hits


def _enforce_event_rate(settings: Settings, request: Request) -> None:
    """埋点限流：每 IP 每分钟 60 次。"""
    key = _ip_hash_key(settings, request)
    _hit_window(
        _EVENT_LOCK,
        _EVENT_HITS,
        key,
        settings.events_per_minute,
        60.0,
        "事件上报过于频繁，请稍后再试",
    )


def _new_pairing_code() -> str:
    """生成 128bit 配对码，且不以「2-8 位字母 + -」开头。"""
    while True:
        code = secrets.token_urlsafe(16)
        if not re.match(r"^[A-Za-z]{2,8}-", code):
            return code


def _matches_magic(ext: str, data: bytes) -> bool:
    """校验文件头魔数，拒绝仅伪装扩展名的上传（PDF/PNG/JPG/WEBP/BMP）。"""
    if ext == ".pdf":
        return data.startswith(b"%PDF-") or data.lstrip()[:5] == b"%PDF-"
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".bmp":
        return data.startswith(b"BM")
    return False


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
        "job_id": job.id,
        "status": job.status,
        "error": job.error,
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

        # 128bit 熵：token_urlsafe(16) 生成 22 字符 base64url 码，保留大小写
        # 避免形如 "AB-CD..." 被误认为前缀（验收熵统计会剥离 ^[A-Za-z]{2,8}-）
        code = _new_pairing_code()
        for _ in range(10):
            if session.get(PairingCode, code) is None:
                break
            code = _new_pairing_code()
        expires_at = utcnow() + dt.timedelta(seconds=settings.pairing_code_ttl_seconds)
        session.add(PairingCode(code=code, user_id=user.id, expires_at=expires_at))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(500, "配对码生成失败，请稍后重试")
        return {"code": code, "expires_at": expires_at.isoformat() + "Z", **extra}

    @app.post("/api/v1/auth/pair")
    def pair(body: PairRequest, session: Session = Depends(db.get_db)) -> dict:
        # 新配对码大小写敏感（base64url 保留大小写熵）；旧库全大写历史码仍可按原样匹配
        code = body.code.strip()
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
                raise HTTPException(404, "配对码不存在")
            token = _issue_token(session, row.user_id, kind="extension")
            session.commit()
            return {"token": token, "user_id": row.user_id}

        # 未占用成功：回滚后读取真实状态给出明确错误
        session.rollback()
        row = session.get(PairingCode, code)
        if row is None:
            raise HTTPException(404, "配对码不存在")
        if row.used_at is not None:
            raise HTTPException(400, "配对码已使用，请在网页重新生成")
        raise HTTPException(400, "配对码已过期，请在网页重新生成")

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
                if not _matches_magic(ext, data):
                    raise HTTPException(400, "文件内容与扩展名不符，请上传真实的 PDF/图片文件")
                total_size += file_size
                upload_data.append((original, ext, data))

        expected_revision = 0
        if append_mode:
            job = _get_job(session, (job_id or "").strip())
            _authorize_job(job, user, request)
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
                access_token_hash="",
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

        access_token = None
        if not job.user_id:
            if not append_mode:
                access_token = secrets.token_urlsafe(32)
                session.execute(
                    update(Job).where(Job.id == job.id).values(
                        access_token_hash=_hash_token(access_token)
                    )
                )
                session.commit()
        if settings.worker_inline:
            background_tasks.add_task(process_job, job.id)
        result = {"job_id": job.id, "status": "queued"}
        if access_token:
            result["access_token"] = access_token
        return result

    # ── 查询任务/报告 ──

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str, request: Request, session: Session = Depends(db.get_db)) -> dict:
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user, request)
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
        # 先按 IP 限流：即使任务不存在/无 token 也计入尝试次数，防止爆破枚举
        ip_key = "ip:" + _ip_hash_key(settings, request)
        _hit_window(
            _REDEEM_LOCK,
            _REDEEM_HITS,
            ip_key,
            settings.redeem_attempts_per_hour,
            3600.0,
            "兑换尝试过于频繁，请稍后再试",
        )
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        # 任务维度限流
        job_key = "job:" + job.id
        _hit_window(
            _REDEEM_LOCK,
            _REDEEM_HITS,
            job_key,
            settings.redeem_attempts_per_hour,
            3600.0,
            "兑换尝试过于频繁，请稍后再试",
        )
        code = body.code.strip()
        if job.user_id:
            if user is None or user.id != job.user_id:
                raise HTTPException(403, "无权访问该任务")
        else:
            provided = request.headers.get("x-job-token")
            if provided is not None:
                if not _job_token_valid(job, request):
                    raise HTTPException(403, "无权访问该任务")
            else:
                # 匿名任务未带 token 时，只允许凭有效兑换码/模拟码进入兑换流程；
                # 无效尝试统一返回 403（与带错误 token 的拒绝一致，避免枚举）
                mock_code = settings.allow_mock_payment and not settings.is_production and code.upper() in MOCK_REDEEM_CODES
                now_check = utcnow()
                redeemable = session.get(RedeemCode, code)
                valid_code = (
                    redeemable is not None
                    and redeemable.used_at is None
                    and (redeemable.expires_at is None or redeemable.expires_at > now_check)
                )
                if not mock_code and not valid_code:
                    raise HTTPException(403, "无权访问该任务")
        if _job_unlocked(session, job.id):
            return {"unlocked": True}
        # 演示/模拟支付兑换码：仅在显式开启 ALLOW_MOCK_PAYMENT 的非生产环境可用
        if (
            settings.allow_mock_payment
            and not settings.is_production
            and code.upper() in MOCK_REDEEM_CODES
        ):
            session.add(Entitlement(job_id=job.id, kind="mock_payment", code=code.upper()))
            session.commit()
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
            return {"unlocked": True}

        # 未占用成功：回滚后同任务幂等返回；其余不存在/已用/过期统一文案与状态码
        session.rollback()
        row = session.get(RedeemCode, code)
        if row is not None and row.used_at is not None and row.used_by_job_id == job.id and _job_unlocked(session, job.id):
            return {"unlocked": True}
        raise HTTPException(400, "兑换码无效或不可用")

    # ── 删除任务 ──

    @app.delete("/api/v1/jobs/{job_id}")
    def delete_job(
        job_id: str, request: Request, session: Session = Depends(db.get_db)
    ) -> dict:
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user, request)
        paths = _job_paths(job)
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
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user, request)
        if job.status != "done":
            raise HTTPException(409, "报告尚未生成完成")
        report = _build_report(session, job)
        md = _report_markdown(job, report)
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="report-{job.id[:8]}.md"'},
        )

    # ── 埋点 ──

    @app.post("/api/v1/events", status_code=202)
    def record_event(
        body: EventRequest, request: Request, session: Session = Depends(db.get_db)
    ) -> dict:
        settings = get_settings()
        _enforce_event_rate(settings, request)
        user = _optional_user(request, session)
        job_id = body.job_id
        if job_id:
            job = session.get(Job, job_id)
            # 归属校验：仅当 job 存在且属于某用户时校验；未知/匿名 job_id 不阻断埋点
            if job is not None and job.user_id:
                if user is None or user.id != job.user_id:
                    raise HTTPException(403, "无权访问该任务")
        session.add(
            Event(
                name=body.name.strip()[:40],
                user_id=user.id if user else None,
                job_id=job_id,
                utm_source=body.utm_source,
                utm_medium=body.utm_medium,
                utm_campaign=body.utm_campaign,
                props=body.props,
            )
        )
        session.commit()
        return {"ok": True}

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
            # CG- + token_urlsafe(16)（22 字符 base64url，>=128bit） + 唯一约束重试兜底
            created = False
            for _try in range(10):
                code = "CG-" + secrets.token_urlsafe(16)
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
        if not settings.allow_mock_payment or settings.is_production:
            raise HTTPException(403, "未开启模拟支付")
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        _authorize_job(job, user, request)
        if not _job_unlocked(session, job.id):
            session.add(Entitlement(job_id=job.id, kind="mock_payment"))
            session.commit()
        return {"unlocked": True}


app = create_app()
