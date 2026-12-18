"""FastAPI 入口：健康检查、配对/微信登录、任务上传与查询、解锁、删除、导出、埋点。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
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

    threading.Thread(target=_loop, name="retention-cleanup", daemon=True).start()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version=settings.version, lifespan=lifespan)

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()] or ["*"]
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

        code = secrets.token_hex(4).upper()
        expires_at = utcnow() + dt.timedelta(seconds=settings.pairing_code_ttl_seconds)
        session.add(PairingCode(code=code, user_id=user.id, expires_at=expires_at))
        session.commit()
        return {"code": code, "expires_at": expires_at.isoformat() + "Z", **extra}

    @app.post("/api/v1/auth/pair")
    def pair(body: PairRequest, session: Session = Depends(db.get_db)) -> dict:
        code = body.code.strip().upper()
        row = session.get(PairingCode, code)
        now = utcnow()
        if row is None:
            raise HTTPException(404, "配对码不存在")
        if row.used_at is not None:
            raise HTTPException(400, "配对码已使用，请在网页重新生成")
        if row.expires_at <= now:
            raise HTTPException(400, "配对码已过期，请在网页重新生成")
        row.used_at = now
        token = _issue_token(session, row.user_id, kind="extension")
        session.commit()
        return {"token": token, "user_id": row.user_id}

    # ── 微信小程序登录 ──

    def _wx_openid_for_code(code: str, settings: Settings) -> str:
        """用微信 code 换 openid；未配置 WX_APPID/WX_SECRET 时走 dev 回落。"""
        if not (settings.wx_appid and settings.wx_secret):
            # dev 模式：同一 code 映射同一测试用户，方便本地联调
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

        # 小程序逐张上传：带 job_id 时把新文件追加到同一任务并重新排队处理
        if append_mode:
            existing_job = _get_job(session, (job_id or "").strip())
            if user is not None and existing_job.user_id and existing_job.user_id != user.id:
                raise HTTPException(403, "无权修改该任务")
            job = existing_job
            existing_paths = [str(p) for p in _job_paths(job)]
        else:
            job = Job(
                user_id=user.id if user else "",
                scenario=((scenario or "auto").strip() or "auto")[:20],
            )
            session.add(job)
            session.flush()
            existing_paths = []

        saved_paths: list[Path] = []
        try:
            if has_text:
                try:
                    payload_raw = json.loads(text_payload or "")
                except ValueError as exc:
                    raise HTTPException(400, "text_payload 不是合法 JSON") from exc
                try:
                    parsed = TextPayload.model_validate(payload_raw)
                except Exception as exc:
                    raise HTTPException(
                        400, "text_payload 格式不正确，需要 {blocks:[{page_no,text}],filename}"
                    ) from exc
                if not parsed.blocks:
                    raise HTTPException(400, "text_payload 中没有文本内容")
                if len(parsed.blocks) > settings.max_pages:
                    raise HTTPException(400, f"合同页数超过上限（最多 {settings.max_pages} 页）")
                job.source = "text"
                job.filename = (parsed.filename or "contract.txt")[:255]
                job.payload = parsed.model_dump()
            else:
                settings.ensure_dirs()
                total_size = 0
                limit = settings.max_upload_mb * 1024 * 1024
                offset = len(existing_paths)
                for i, up in enumerate(uploads):
                    original = Path(up.filename or "upload.pdf").name
                    ext = Path(original).suffix.lower()
                    if ext not in PDF_EXTS | IMAGE_EXTS:
                        raise HTTPException(400, "仅支持 PDF、JPG、PNG、WEBP 格式的文件")
                    data = await up.read()
                    if not data:
                        raise HTTPException(400, "上传文件为空")
                    if len(data) > limit:
                        raise HTTPException(400, f"单个文件不能超过 {settings.max_upload_mb} MB")
                    total_size += len(data)
                    dest = settings.upload_dir / f"{job.id}_{offset + i}{ext}"
                    dest.write_bytes(data)
                    saved_paths.append(dest)
                job.source = "file"
                job.file_path = json.dumps(existing_paths + [str(p) for p in saved_paths], ensure_ascii=False)
                if not append_mode:
                    job.filename = Path(uploads[0].filename or "upload").name[:255]
                    job.mime = uploads[0].content_type or "application/octet-stream"
                job.file_size = (job.file_size or 0) + total_size
                if append_mode:
                    # 追加后按合并后的全部文件重新解析；清掉旧报告避免读到过期结果
                    old_report = session.scalar(select(Report).where(Report.job_id == job.id))
                    if old_report is not None:
                        session.delete(old_report)
                    job.status = "queued"
                    job.stage = "queued"
                    job.progress = 0
                    job.error = None
                    job.engine_mode = None
                    job.degrade_reason = None
                    job.started_at = None
                    job.finished_at = None
            session.commit()
        except HTTPException:
            # 保存到一半失败时清掉已写入的文件
            for p in saved_paths:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            session.rollback()
            raise

        if settings.worker_inline:
            background_tasks.add_task(process_job, job.id)
        return {"job_id": job.id, "status": "queued"}

    # ── 查询任务/报告 ──

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str, request: Request, session: Session = Depends(db.get_db)) -> dict:
        job = _get_job(session, job_id)
        user = _optional_user(request, session)
        if user is not None and job.user_id and job.user_id != user.id:
            raise HTTPException(403, "无权查看该任务")
        return _serialize_job(session, job)

    # ── 兑换码解锁 ──

    @app.post("/api/v1/jobs/{job_id}/redeem")
    def redeem_job(job_id: str, body: RedeemRequest, session: Session = Depends(db.get_db)) -> dict:
        settings = get_settings()
        job = _get_job(session, job_id)
        if _job_unlocked(session, job.id):
            return {"unlocked": True}
        code = body.code.strip().upper()
        # 演示/模拟支付兑换码：未接真实支付时用于本地与内测闭环解锁
        if settings.allow_mock_payment and (
            code in MOCK_REDEEM_CODES or re.match(r"^MOCK-[A-Z0-9]{4,}$", code)
        ):
            session.add(Entitlement(job_id=job.id, kind="mock_payment", code=code))
            session.commit()
            return {"unlocked": True}
        row = session.get(RedeemCode, code)
        now = utcnow()
        if row is None:
            raise HTTPException(404, "兑换码不存在")
        if row.expires_at is not None and row.expires_at <= now:
            raise HTTPException(400, "兑换码已过期")
        if row.used_at is not None and row.used_by_job_id != job.id:
            raise HTTPException(400, "兑换码已被使用")
        row.used_at = row.used_at or now
        row.used_by_job_id = job.id
        session.add(Entitlement(job_id=job.id, kind="redeem", code=row.code))
        session.commit()
        return {"unlocked": True}

    # ── 删除任务 ──

    @app.delete("/api/v1/jobs/{job_id}")
    def delete_job(job_id: str, session: Session = Depends(db.get_db)) -> dict:
        job = session.get(Job, job_id)
        if job is None:
            raise HTTPException(404, "任务不存在")
        paths = _job_paths(job)
        session.delete(job)
        session.commit()
        for p in paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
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
        if user is not None and job.user_id and job.user_id != user.id:
            raise HTTPException(403, "无权查看该任务")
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
        user = _optional_user(request, session)
        session.add(
            Event(
                name=body.name.strip()[:40],
                user_id=user.id if user else None,
                job_id=body.job_id,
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
        if not x_admin_token or not secrets.compare_digest(x_admin_token, settings.admin_token):
            raise HTTPException(401, "管理口令不正确")
        expires_at = (
            utcnow() + dt.timedelta(days=body.expires_days) if body.expires_days else None
        )
        codes: list[str] = []
        for _ in range(body.count):
            # 生成不与已有兑换码冲突的码（6 位 hex 冲突概率极低，仍兜底重试）
            for _try in range(5):
                code = "CG-" + secrets.token_hex(3).upper()
                if session.get(RedeemCode, code) is None:
                    break
            session.add(RedeemCode(code=code, note=body.note, expires_at=expires_at))
            codes.append(code)
        session.commit()
        return {"codes": codes}

    # ── 模拟支付（演示解锁，MVP 无真实支付通道） ──

    @app.post("/api/v1/jobs/{job_id}/mock-pay")
    def mock_pay(job_id: str, session: Session = Depends(db.get_db)) -> dict:
        settings = get_settings()
        if not settings.allow_mock_payment:
            raise HTTPException(403, "未开启模拟支付")
        job = _get_job(session, job_id)
        if not _job_unlocked(session, job.id):
            session.add(Entitlement(job_id=job.id, kind="mock_payment"))
            session.commit()
        return {"unlocked": True}


app = create_app()
