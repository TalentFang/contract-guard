"""M2 埋点服务：事件协议校验/归一化、去重、防伪、服务端权威事件、留存清理与漏斗查询。

隐私约束：不存合同原文、文件名、IP、原始 job_id、user_id、token、openid 或兑换码；
任务只通过随机 128bit track_id（Job.analytics_id）关联，匿名标识由客户端随机生成。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import re
import secrets
import unicodedata
import uuid
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..models import Event, Job, utcnow

logger = logging.getLogger(__name__)

# ── 事件白名单与旧客户端映射 ──
FUNNEL_STEPS = (
    ("visit", "访问"),
    ("upload_start", "开始上传"),
    ("upload_success", "上传成功"),
    ("report_done", "报告生成"),
    ("paywall_view", "付费墙曝光"),
    ("unlock", "解锁"),
)
STORABLE_EVENTS = frozenset(
    {"visit", "upload_start", "upload_success", "report_done", "unlock", "error",
     "paywall_view", "report_view", "checkout_start"}
)
SERVER_ONLY_EVENTS = frozenset({"upload_success", "report_done", "unlock"})
CLIENT_IGNORED_EVENTS = frozenset({"upload_success", "report_done", "unlock", "redeem_success"})
LEGACY_NAME_MAP = {
    "web_open": "visit",
    "app_launch": "visit",
    "page_view": "visit",
    "install": "visit",
    "upload": "upload_start",
    "upload_submit": "upload_start",
    "files_picked": "upload_start",
    "paywall": "paywall_view",
    "report_view_locked": "paywall_view",
    "paywall_view": "paywall_view",
    "unlock_click": "paywall_view",
    "report": "report_view",
    "report_open": "report_view",
    "report_view_unlocked": "report_view",
    "pay": "checkout_start",
    "checkout": "checkout_start",
    "checkout_start": "checkout_start",
    "error": "error",
}
SOURCE_VALUES = frozenset({"web", "extension", "miniprogram", "server", "unknown", "legacy"})
JOB_SOURCE_VALUES = frozenset({"web", "extension", "miniprogram"})

ANON_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{8,64}$")
PAGE_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]*$")
UTM_RE = re.compile(r"^[A-Za-z0-9_.+-]+$")
HEX16_RE = re.compile(r"[0-9a-fA-F]{16,}")
CODE_RE = re.compile(r"CG-[A-Za-z0-9]{20,}")
SENSITIVE_WORDS = (
    "job_id", "jobid", "code", "token", "openid", "filename", "file_name",
    "contract", "prompt", "text", "content",
)

MAX_EVENT_PROP_KEYS = 10
MAX_EVENT_PROPS_BYTES = 1024

PROPS_ENUMS: dict[str, set[str]] = {
    "scenario": {"rental", "labor", "insurance", "training_loan", "fitness", "general", "other"},
    "file_type": {"pdf", "doc", "docx", "txt", "jpg", "jpeg", "png", "other"},
    "result": {"ok", "error", "skipped", "ignored"},
}
PROPS_REGEX: dict[str, re.Pattern[str]] = {
    "channel": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
    "error_code": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
    "step": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
    "variant": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
    "page": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
    "scene": re.compile(r"^[A-Za-z0-9_-]{1,64}$"),
    "from": re.compile(r"^[A-Za-z0-9_-]{1,32}$"),
}
PROPS_ALLOWED = frozenset(
    {"scenario", "file_type", "size_kb", "mock", "channel", "result", "error_code",
     "step", "variant", "page", "scene", "from"}
)
UTM_LIMITS = {
    "utm_source": 80,
    "utm_medium": 80,
    "utm_campaign": 120,
    "utm_term": 120,
    "utm_content": 120,
}


def _canonical_key(key: str) -> str:
    normalized = unicodedata.normalize("NFKC", key).lower().strip().replace("_", "").replace("-", "")
    return normalized


_CANON_LOOKUP = {_canonical_key(k): k for k in PROPS_ALLOWED}


def sanitize_props(raw: Any) -> tuple[dict[str, Any], int]:
    """严格校验 props 结构并做白名单归一化；未知/敏感键静默丢弃并计数。"""
    if raw is None:
        return {}, 0
    if not isinstance(raw, dict):
        raise ValueError("props 必须是对象")
    if len(raw) > MAX_EVENT_PROP_KEYS:
        raise ValueError(f"props 最多 {MAX_EVENT_PROP_KEYS} 个键")
    for key, value in raw.items():
        if not isinstance(key, str) or not key or len(key) > 40:
            raise ValueError("props 键名必须是不超过 40 字符的字符串")
        if isinstance(value, (dict, list, tuple, set)):
            raise ValueError("props 值仅支持字符串、数字、布尔值或 null")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("props 数值必须是有限数")
        if isinstance(value, str) and len(value) > 200:
            raise ValueError("props 字符串值不能超过 200 字符")
    try:
        size = len(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise ValueError("props 不是合法 JSON 对象") from exc
    if size > MAX_EVENT_PROPS_BYTES:
        raise ValueError(f"props 序列化后不能超过 {MAX_EVENT_PROPS_BYTES} 字节")

    clean: dict[str, Any] = {}
    dropped = 0
    for key, value in raw.items():
        canonical = _CANON_LOOKUP.get(_canonical_key(key))
        if canonical is None:
            dropped += 1
            continue
        if canonical in PROPS_ENUMS:
            if isinstance(value, str) and value in PROPS_ENUMS[canonical]:
                clean[canonical] = value
            else:
                dropped += 1
        elif canonical == "size_kb":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                dropped += 1
            elif value < 0 or value > 1_048_576:
                dropped += 1
            else:
                clean[canonical] = int(value)
        elif canonical == "mock":
            if isinstance(value, bool):
                clean[canonical] = value
            else:
                dropped += 1
        else:
            pattern = PROPS_REGEX[canonical]
            if isinstance(value, str) and pattern.fullmatch(value):
                clean[canonical] = value
            else:
                dropped += 1
    return clean, dropped


def _has_sensitive(text: str) -> bool:
    lowered = text.lower()
    if any(word in lowered for word in SENSITIVE_WORDS):
        return True
    if CODE_RE.search(text) or HEX16_RE.search(text):
        return True
    return False


def normalize_anon_id(value: Any) -> str | None:
    if isinstance(value, str) and ANON_RE.fullmatch(value):
        return value
    return None


def normalize_page_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    decoded = unquote(value)
    cut = decoded.split("?", 1)[0].split("#", 1)[0].strip()
    if not cut:
        return None
    if ".." in cut or "=" in cut:
        return None
    if not cut.startswith("/"):
        cut = "/" + cut
    cut = cut[:200]
    if not PAGE_PATH_RE.fullmatch(cut):
        return None
    if _has_sensitive(cut):
        return None
    return cut


def normalize_referrer(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if len(host) > 255 or _has_sensitive(host):
        return None
    return f"{parsed.scheme.lower()}://{host}"


def normalize_utm(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    text = text.strip().split("?", 1)[0].split("#", 1)[0].strip()
    if not text:
        return None
    text = text[:limit]
    if not UTM_RE.fullmatch(text):
        return None
    if _has_sensitive(text):
        return None
    return text


def parse_occurred_at(value: Any) -> dt.datetime | None:
    """解析客户端参考时间（ISO 或 epoch 秒/毫秒）；格式非法抛 ValueError。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("occurred_at 格式不正确")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise ValueError("occurred_at 格式不正确")
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("occurred_at 格式不正确") from exc
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError("occurred_at 格式不正确") from exc
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return parsed
    raise ValueError("occurred_at 格式不正确")


def _optional_short_str(body: dict[str, Any], key: str) -> str | None:
    if key not in body or body[key] is None:
        return None
    value = body[key]
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError(f"{key} 必须是不超过 32 字符的字符串")
    return value.strip() or None


class ClientEventValidationError(ValueError):
    """客户端事件核心契约错误（返回 400）。"""


def validate_client_payload(body: Any) -> dict[str, Any]:
    """校验事件核心字段（400 类），返回归一化前的中间结构。"""
    if not isinstance(body, dict):
        raise ClientEventValidationError("请求体必须是 JSON 对象")
    raw_name = body.get("name") if "name" in body else body.get("event")
    if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 40:
        raise ClientEventValidationError("name 必须是不超过 40 字符的非空字符串")
    name = raw_name.strip()

    event_id = body.get("event_id")
    if event_id is not None:
        if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
            raise ClientEventValidationError("event_id 格式不正确")
        # 服务端权威事件使用 srv: 命名空间，客户端不得预占/伪造（防止吞掉 unlock/report_done）
        if event_id.lower().startswith("srv:"):
            raise ClientEventValidationError("event_id 使用了保留前缀")

    # 未知/忽略事件固定 202 ignored：在 props/utm 结构校验前短路，不因脏 props 返回 400。
    _mapped, _extra, _ignored = map_event_name(name)
    if _ignored:
        return {
            "name": name,
            "event_id": event_id,
            "ignored": True,
            "props": {},
            "dropped_props": 0,
            "utm_obj": {},
            "occurred_at": None,
            "job_id": None,
            "track_id": None,
            "body": body,
        }

    raw_props = body.get("props")
    if raw_props is not None and not isinstance(raw_props, dict):
        raise ClientEventValidationError("props 必须是对象")
    # 旧客户端/旧 Web 缓存把白名单 props 放在顶层（如 file_type/size_kb/mock），按白名单合并入 props；
    # 显式 props 优先，顶层仅补齐未出现的键。
    merged_props: dict[str, Any] = dict(raw_props or {})
    for key in PROPS_ALLOWED:
        if key not in merged_props and key in body:
            merged_props[key] = body[key]
    try:
        props, dropped = sanitize_props(merged_props)
    except ValueError as exc:
        raise ClientEventValidationError(str(exc)) from exc

    utm_obj = body.get("utm")
    if utm_obj is not None and not isinstance(utm_obj, dict):
        raise ClientEventValidationError("utm 必须是对象")
    try:
        occurred_at = parse_occurred_at(body.get("occurred_at", body.get("ts")))
    except ValueError as exc:
        raise ClientEventValidationError(str(exc)) from exc
    try:
        job_id = _optional_short_str(body, "job_id")
        track_id = _optional_short_str(body, "track_id")
    except ValueError as exc:
        raise ClientEventValidationError(str(exc)) from exc

    return {
        "name": name,
        "event_id": event_id,
        "props": props,
        "dropped_props": dropped,
        "utm_obj": utm_obj or {},
        "occurred_at": occurred_at,
        "job_id": job_id,
        "track_id": track_id,
        "body": body,
    }


def map_event_name(name: str) -> tuple[str | None, str | None, bool]:
    """返回 (canonical_name, extra_step, ignored)。旧客户端事件名映射到新漏斗事件。"""
    if name in CLIENT_IGNORED_EVENTS:
        return None, None, True
    mapped = LEGACY_NAME_MAP.get(name, name)
    if mapped in CLIENT_IGNORED_EVENTS or mapped in SERVER_ONLY_EVENTS:
        return None, None, True
    if mapped not in STORABLE_EVENTS:
        return None, None, True
    extra_step = "install" if name == "install" else None
    return mapped, extra_step, False


def _same_origin(origin: str, request) -> bool:
    try:
        parsed = urlsplit(origin)
        base = urlsplit(str(request.base_url))
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return parsed.scheme.lower() == base.scheme.lower() and parsed.netloc.lower() == base.netloc.lower()


def _valid_extension_origin(origin: str, settings) -> bool:
    """仅接受格式合法的扩展 Origin，并支持可选的扩展 ID 白名单。

    chrome-extension ID 固定 32 位 a-p；moz-extension 为 UUID。
    若配置 ANALYTICS_EXTENSION_IDS（逗号分隔），则仅这些 ID 记为 extension。
    """
    if not origin or origin != origin.strip():
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    # Origin 必须是纯 scheme://host，不允许 path/query/fragment/userinfo/port。
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False
    host = parsed.netloc.lower()
    if parsed.scheme == "chrome-extension":
        if re.fullmatch(r"[a-p]{32}", host) is None:
            return False
    elif parsed.scheme == "moz-extension":
        if re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            host,
        ) is None:
            return False
    else:
        return False
    allowed = {
        x.strip().lower()
        for x in (getattr(settings, "analytics_extension_ids", "") or "").split(",")
        if x.strip()
    }
    return not allowed or host in allowed


def derive_source(request, settings, associated_job: Job | None = None) -> str:
    """服务端推导事件来源，忽略客户端 JSON 里的 source（防伪造）。"""
    origin = (request.headers.get("origin") or "").strip()
    if origin and _valid_extension_origin(origin, settings):
        return "extension"
    if origin:
        configured = {
            o.strip().lower()
            for o in (settings.cors_origins or "").split(",")
            if o.strip() and o.strip() != "*"
        }
        if origin.lower() in configured or _same_origin(origin, request):
            return "web"
        return "unknown"
    client_header = (request.headers.get("x-cg-client") or "").strip().lower()
    if client_header == "miniprogram":
        return "miniprogram"
    if associated_job is not None and associated_job.source in JOB_SOURCE_VALUES:
        return associated_job.source
    return "unknown"


def _first_present(body: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return None


def extract_utm(body: dict[str, Any], utm_obj: dict[str, Any]) -> dict[str, str | None]:
    """顶层字段优先于旧客户端嵌套 utm 对象；非法值置 NULL，不存原值。"""
    out: dict[str, str | None] = {}
    for key, limit in UTM_LIMITS.items():
        short = key.removeprefix("utm_")
        raw = body.get(key)
        if raw is None:
            raw = utm_obj.get(key)
        if raw is None:
            raw = utm_obj.get(short)
        out[key] = normalize_utm(raw, limit)
    return out


def resolve_optional_user(session: Session, request, main_mod) -> str | None:
    """仅用于 /events 的旧客户端兼容：无效 token 不报错、不记录，返回 None。"""
    try:
        token = main_mod._bearer(request)
        if not token:
            return None
        user = main_mod._user_from_token(session, token)
        return user.id if user is not None else None
    except Exception:  # noqa: BLE001 —— 鉴权辅助异常不得影响匿名埋点
        return None


def find_associated_job(
    session: Session, *, job_id: str | None, track_id: str | None, user_id: str | None
) -> Job | None:
    """定位并校验任务归属（不泄露枚举）；无权限/不存在/异常统一返回 None。"""
    try:
        # 新 SDK（决定 A）：track_id 是随机 128bit capability，匹配即关联，不要求 Bearer。
        if track_id:
            matched = session.scalar(select(Job).where(Job.analytics_id == track_id))
            if matched is not None:
                return matched
        # 旧客户端：job_id 路径仍做可选 Authorization 归属校验；无权限/不存在统一 None。
        if job_id:
            job = session.get(Job, job_id)
            if job is None:
                return None
            if job.user_id:
                if not user_id or job.user_id != user_id:
                    return None
            return job
        return None
    except Exception:  # noqa: BLE001
        return None


def _event_row(
    *,
    name: str,
    source: str,
    event_id: str,
    anon_id: str | None = None,
    session_id: str | None = None,
    job_ref: str | None = None,
    occurred_at: dt.datetime | None = None,
    page_path: str | None = None,
    referrer: str | None = None,
    utm: dict[str, str | None] | None = None,
    props: dict[str, Any] | None = None,
) -> Event:
    utm = utm or {}
    return Event(
        name=name,
        event_id=event_id,
        source=source if source in SOURCE_VALUES else "unknown",
        anon_id=anon_id,
        session_id=session_id,
        job_ref=job_ref,
        occurred_at=occurred_at,
        page_path=page_path,
        referrer=referrer,
        utm_source=utm.get("utm_source"),
        utm_medium=utm.get("utm_medium"),
        utm_campaign=utm.get("utm_campaign"),
        utm_term=utm.get("utm_term"),
        utm_content=utm.get("utm_content"),
        props=props or {},
        # 历史列一律 NULL（不存 user_id / 原始 job_id）
        user_id=None,
        job_id=None,
    )


def store_event_isolated(session: Session, event: Event) -> bool:
    """在 savepoint 内写入事件；重复 event_id/任何异常都不得影响主业务。"""
    try:
        with session.begin_nested():
            session.add(event)
            session.flush()
        return True
    except IntegrityError:
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("analytics event skipped: %s", type(exc).__name__)
        return False


def record_server_event(session: Session, job: Job | None, name: str, props: dict | None = None) -> bool:
    """服务端权威事件（upload_success/report_done/unlock），固定 event_id 幂等。"""
    if job is None or not getattr(job, "analytics_id", None):
        return False
    event_id = f"srv:{name}:{job.analytics_id}"
    source = job.source if job.source in JOB_SOURCE_VALUES else "server"
    event = _event_row(
        name=name,
        source=source,
        event_id=event_id,
        anon_id=normalize_anon_id(job.anon_id),
        session_id=normalize_anon_id(job.session_id),
        job_ref=job.analytics_id,
        occurred_at=utcnow(),
        props=props or {},
    )
    return store_event_isolated(session, event)


def store_client_event(
    session: Session,
    request,
    settings,
    parsed: dict[str, Any],
    user_id: str | None,
) -> tuple[bool, bool]:
    """落库一条客户端事件，返回 (stored, ignored)。业务上恒返回 202。"""
    name, extra_step, ignored = map_event_name(parsed["name"])
    if ignored or parsed.get("ignored") or name is None:
        return False, True
    body = parsed["body"]
    job = find_associated_job(
        session,
        job_id=parsed["job_id"],
        track_id=parsed["track_id"],
        user_id=user_id,
    )
    source = derive_source(request, settings, job)
    anon_id = normalize_anon_id(_first_present(body, "anon_id", "client_id"))
    session_id = normalize_anon_id(body.get("session_id"))
    page_path = normalize_page_path(_first_present(body, "page_path", "path"))
    referrer = normalize_referrer(body.get("referrer"))
    utm = extract_utm(body, parsed["utm_obj"])
    props = dict(parsed["props"])
    if extra_step and "step" not in props:
        props["step"] = extra_step
    event_id = parsed["event_id"] or ("evt_" + uuid.uuid4().hex)
    event = _event_row(
        name=name,
        source=source,
        event_id=event_id,
        anon_id=anon_id,
        session_id=session_id,
        job_ref=job.analytics_id if job is not None else None,
        occurred_at=parsed["occurred_at"],
        page_path=page_path,
        referrer=referrer,
        utm=utm,
        props=props,
    )
    stored = store_event_isolated(session, event)
    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001 —— 埋点失败不得导致 5xx
        logger.warning("analytics commit skipped: %s", type(exc).__name__)
        session.rollback()
        return False, False
    return stored, False


# ── 留存清理（180 天，幂等分批） ──


def scrub_event_refs(session: Session, track_ids: list[str]) -> int:
    """任务删除/过期时清除事件中的任务关联键（job_ref），保留匿名聚合事件本身。"""
    ids = [tid for tid in track_ids if tid]
    if not ids:
        return 0
    result = session.execute(
        update(Event).where(Event.job_ref.in_(ids)).values(job_ref=None)
    )
    return int(result.rowcount or 0)


def cleanup_expired_events(settings=None) -> int:
    """删除 created_at 早于 now - EVENT_RETENTION_DAYS 的事件，返回删除条数。

    分批（默认 500/短事务），幂等；异常隔离不影响其他清理任务。
    """
    from .. import db
    from ..config import get_settings

    settings = settings or get_settings()
    factory = db.get_session_factory()
    cutoff = utcnow() - dt.timedelta(days=max(1, settings.event_retention_days))
    batch_size = max(1, min(5000, settings.event_cleanup_batch_size))
    removed = 0
    consecutive_errors = 0
    while True:
        try:
            with factory() as session:
                ids = [
                    row[0]
                    for row in session.query(Event.id)
                    .filter(Event.created_at < cutoff)
                    .order_by(Event.id.asc())
                    .limit(batch_size)
                    .all()
                ]
                if not ids:
                    break
                result = session.execute(delete(Event).where(Event.id.in_(ids)))
                session.commit()
                removed += int(result.rowcount or 0)
                consecutive_errors = 0
        except OperationalError:
            # SQLite busy / 表未就绪等瞬时错误：有限重试，避免后台线程死循环
            consecutive_errors += 1
            if consecutive_errors > 3:
                logger.warning("cleanup_expired_events skipped after retries")
                break
            import time as _time

            _time.sleep(0.05)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cleanup_expired_events failed: %s", type(exc).__name__)
            break
    return removed


# ── 管理员漏斗/汇总查询 ──


class AnalyticsQueryError(ValueError):
    """查询参数错误（400）。"""


def parse_date(value: str | None, default: dt.date) -> dt.date:
    if value is None or value == "":
        return default
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise AnalyticsQueryError("日期格式应为 YYYY-MM-DD") from exc


def _filter_events(events: list[Event], filters: dict[str, str | None]) -> list[Event]:
    if not any(filters.values()):
        return events
    allowed_users: set[str] = set()
    for e in events:
        if e.name != "visit" or not e.anon_id:
            continue
        if filters.get("source") and e.source != filters["source"]:
            continue
        if filters.get("utm_source") and e.utm_source != filters["utm_source"]:
            continue
        if filters.get("utm_medium") and e.utm_medium != filters["utm_medium"]:
            continue
        if filters.get("utm_campaign") and e.utm_campaign != filters["utm_campaign"]:
            continue
        allowed_users.add(e.anon_id)
    out: list[Event] = []
    for e in events:
        if e.anon_id:
            if e.anon_id in allowed_users:
                out.append(e)
        else:
            if filters.get("source") and e.source != filters["source"]:
                continue
            if filters.get("utm_source") and e.utm_source != filters["utm_source"]:
                continue
            if filters.get("utm_medium") and e.utm_medium != filters["utm_medium"]:
                continue
            if filters.get("utm_campaign") and e.utm_campaign != filters["utm_campaign"]:
                continue
            out.append(e)
    return out


def _ratio(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den, 6)


def _compute_funnel(
    events: list[Event],
    *,
    window_days: int,
    visit_from: dt.date | None = None,
    visit_to: dt.date | None = None,
    min_cohort: int = 0,
) -> dict[str, Any]:
    """按用户计算单调漏斗；visit_from/visit_to 限定队列首访日期，后续步骤可在 window_days 内跨出查询区间。"""
    by_user: dict[str, list[Event]] = {}
    for e in events:
        if e.anon_id:
            by_user.setdefault(e.anon_id, []).append(e)
    def _event_time(e: Event) -> dt.datetime:
        # 服务端权威时间：漏斗排序、首访日期与 window deadline 一律使用 created_at；
        # 客户端 occurred_at 仅作参考字段存储，不参与任何漏斗计算。
        return e.created_at

    for items in by_user.values():
        items.sort(key=lambda e: (_event_time(e), e.id or 0))

    visits: dict[str, dt.datetime] = {}
    for anon_id, items in by_user.items():
        visit_events = [e for e in items if e.name == "visit"]
        if not visit_events:
            continue
        first_visit = _event_time(visit_events[0])
        if visit_from is not None and first_visit.date() < visit_from:
            continue
        if visit_to is not None and first_visit.date() > visit_to:
            continue
        visits[anon_id] = first_visit

    visit_users = len(visits)
    raw_users: dict[str, int] = {}
    reached: dict[str, set[str]] = {step: set() for step, _ in FUNNEL_STEPS}
    for step, _label in FUNNEL_STEPS:
        for e in events:
            if e.name == step and e.anon_id in visits:
                raw_users[step] = raw_users.get(step, 0) + 1
    # raw_users 是去重用户数
    raw_users = {}
    for step, _label in FUNNEL_STEPS:
        raw_users[step] = len({e.anon_id for e in events if e.name == step and e.anon_id in visits})

    for anon_id, first_visit in visits.items():
        items = by_user[anon_id]
        prev_time = first_visit
        reached["visit"].add(anon_id)
        deadline = first_visit + dt.timedelta(days=window_days)
        for step, _label in FUNNEL_STEPS[1:]:
            candidates = [
                e for e in items
                if e.name == step and prev_time <= _event_time(e) <= deadline
            ]
            if not candidates:
                break
            prev_time = _event_time(candidates[0])
            reached[step].add(anon_id)

    steps: list[dict[str, Any]] = []
    suppressed_cells = 0
    # K 抑制：首访 cohort 小样本整组抑制；任一后续步骤人数落在 (0,K) 也整组抑制，
    # 避免小步骤被直接读出或用可见步骤/总计做差集反推。
    suppress_all = 0 < visit_users < min_cohort
    if not suppress_all and min_cohort > 0:
        for step, _label in FUNNEL_STEPS[1:]:
            c = len(reached[step])
            if 0 < c < min_cohort:
                suppress_all = True
                break
    if suppress_all:
        for step, label in FUNNEL_STEPS:
            steps.append(
                {
                    "step": step,
                    "label": label,
                    "users": None,
                    "raw_users": None,
                    "conversion_from_visit": None,
                    "conversion_from_prev": None,
                    "suppressed": True,
                }
            )
        suppressed_cells = len(FUNNEL_STEPS)
        return {
            "visit_users": None,
            # 被抑制时不返回任何精确人数（含 raw_visit_users / 涉及用户数）
            "raw_visit_users": None,
            "steps": steps,
            "suppressed": True,
            "suppressed_cells": suppressed_cells,
        }
    prev_count = visit_users
    for step, label in FUNNEL_STEPS:
        count = len(reached[step])
        raw = raw_users.get(step, 0)
        # 诊断字段 raw_users 同样受 K 保护：落在 (0,K) 时置空，不返回小样本精确人数
        if 0 < raw < min_cohort:
            raw = None
        steps.append(
            {
                "step": step,
                "label": label,
                "users": count,
                "raw_users": raw,
                "conversion_from_visit": _ratio(count, visit_users),
                "conversion_from_prev": _ratio(count, prev_count),
                "suppressed": False,
            }
        )
        prev_count = count
    return {
        "visit_users": visit_users,
        "raw_visit_users": visit_users,
        "steps": steps,
        "suppressed": False,
        "suppressed_cells": 0,
    }


def query_funnel(
    session: Session,
    *,
    date_from: dt.date,
    date_to: dt.date,
    window_days: int,
    min_cohort: int,
    filters: dict[str, str | None],
    daily: bool = False,
) -> dict[str, Any]:
    if date_to < date_from:
        raise AnalyticsQueryError("date_to 不能早于 date_from")
    if (date_to - date_from).days + 1 > 180:
        raise AnalyticsQueryError("查询区间不能超过 180 天")
    start = dt.datetime.combine(date_from, dt.time.min)
    # 查询事件范围向右延伸 window_days：队列首访在 [date_from, date_to]，后续转化允许跨出 date_to。
    end = dt.datetime.combine(date_to + dt.timedelta(days=window_days + 1), dt.time.min)
    events = (
        session.query(Event)
        .filter(Event.created_at >= start, Event.created_at < end)
        .order_by(Event.created_at.asc(), Event.id.asc())
        .all()
    )
    events = _filter_events(events, filters)
    overall = _compute_funnel(
        events,
        window_days=window_days,
        visit_from=date_from,
        visit_to=date_to,
        min_cohort=min_cohort,
    )
    result: dict[str, Any] = {
        "range": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "window_days": window_days,
        "filters": {k: v for k, v in filters.items() if v},
        "min_cohort_size": min_cohort,
        "visit_users": overall["visit_users"],
        "steps": overall["steps"],
        "suppressed": overall["suppressed"],
        "suppressed_cells": overall["suppressed_cells"],
    }
    if daily:
        days: list[dict[str, Any]] = []
        total_suppressed_cells = 0
        any_day_suppressed = False
        cursor = date_from
        while cursor <= date_to:
            cohort = _compute_funnel(
                events,
                window_days=window_days,
                visit_from=cursor,
                visit_to=cursor,
                min_cohort=min_cohort,
            )
            days.append(
                {
                    "date": cursor.isoformat(),
                    "visit_users": cohort["visit_users"],
                    "steps": cohort["steps"],
                    "suppressed": cohort["suppressed"],
                }
            )
            if cohort["suppressed"]:
                any_day_suppressed = True
            total_suppressed_cells += cohort["suppressed_cells"]
            cursor += dt.timedelta(days=1)
        result["daily"] = days
        if any_day_suppressed:
            # 互补抑制：任一日队列被抑制时，整体漏斗也整体置空，防止“整体 - 可见日”差集反推。
            result["visit_users"] = None
            result["suppressed"] = True
            result["steps"] = [
                {
                    "step": step,
                    "label": label,
                    "users": None,
                    "raw_users": None,
                    "conversion_from_visit": None,
                    "conversion_from_prev": None,
                    "suppressed": True,
                }
                for step, label in FUNNEL_STEPS
            ]
        result["suppressed_cells"] = total_suppressed_cells
    return result


def query_summary(
    session: Session,
    *,
    date_from: dt.date,
    date_to: dt.date,
    min_cohort: int,
    filters: dict[str, str | None],
) -> dict[str, Any]:
    if date_to < date_from:
        raise AnalyticsQueryError("date_to 不能早于 date_from")
    if (date_to - date_from).days + 1 > 180:
        raise AnalyticsQueryError("查询区间不能超过 180 天")
    start = dt.datetime.combine(date_from, dt.time.min)
    end = dt.datetime.combine(date_to + dt.timedelta(days=1), dt.time.min)
    events = (
        session.query(Event)
        .filter(Event.created_at >= start, Event.created_at < end)
        .order_by(Event.created_at.asc(), Event.id.asc())
        .all()
    )
    events = _filter_events(events, filters)

    suppressed_cells = 0

    def _bucket(rows: list[Event]) -> dict[str, Any]:
        nonlocal suppressed_cells
        count = len(rows)
        user_ids = {e.anon_id for e in rows if e.anon_id}
        users = len(user_ids)
        if 0 < users < min_cohort:
            suppressed_cells += 1
            return {"events": None, "users": None, "suppressed": True}
        return {"events": count, "users": users, "suppressed": False}

    by_name_rows: dict[str, list[Event]] = {}
    by_source_rows: dict[str, list[Event]] = {}
    utm_rows: dict[tuple[str | None, str | None, str | None], list[Event]] = {}
    for e in events:
        by_name_rows.setdefault(e.name, []).append(e)
        by_source_rows.setdefault(e.source or "unknown", []).append(e)
        utm_rows.setdefault((e.utm_source, e.utm_medium, e.utm_campaign), []).append(e)

    by_name = {name: _bucket(rows) for name, rows in sorted(by_name_rows.items())}
    by_source = {src: _bucket(rows) for src, rows in sorted(by_source_rows.items())}
    # 全量 UTM 桶（不做 top-N 截断）：若只返回前 N，小样本尾部桶既不计入抑制，
    # 又可通过 total - 可见桶之和反推，因此这里返回并参与抑制计算所有桶。
    top_utm = []
    for (source, medium, campaign), rows in sorted(
        utm_rows.items(), key=lambda kv: (-len(kv[1]), kv[0])
    ):
        bucket = _bucket(rows)
        top_utm.append(
            {
                "utm_source": source,
                "utm_medium": medium,
                "utm_campaign": campaign,
                **bucket,
            }
        )

    # 联合抑制（全表互补）：只要任一分桶落在 (0,K)，或任意两个不同维度单元
    # （总量 / by_name / by_source / top_utm）的可见计数差落在 (0,K)，就整表置空。
    # 原因：即使每个可见桶都 >= K，跨维度相减仍可能还原出 <K 的重叠子集
    # （例如 by_name.visit=10 与 by_source.web=7 相差 3 人）。
    def _diff_leaks(values: list[int], k: int) -> bool:
        for i in range(len(values)):
            for j in range(i + 1, len(values)):
                diff = abs(values[i] - values[j])
                if 0 < diff < k:
                    return True
        return False

    joint_suppression = suppressed_cells > 0
    if min_cohort > 0 and not joint_suppression:
        metric_groups: list[list[int]] = [
            [len(events), len({e.anon_id for e in events if e.anon_id})]
        ]
        group_metrics: list[list[int]] = []
        for buckets in (by_name.values(), by_source.values(), top_utm):
            vals: list[int] = []
            for b in buckets:
                vals.extend([b["events"], b["users"]])
            group_metrics.append(vals)
        # 跨维度比较：把总量组与每一个维度组互相比较；不同维度组之间也互相比较
        flat_groups = [metric_groups[0]] + group_metrics
        for i in range(len(flat_groups)):
            for j in range(i + 1, len(flat_groups)):
                if _diff_leaks(flat_groups[i] + flat_groups[j], min_cohort):
                    # 仅当差异来自跨组时才算泄漏；同组内部差集不会还原独立小样本桶
                    for a in flat_groups[i]:
                        for b in flat_groups[j]:
                            if 0 < abs(a - b) < min_cohort:
                                joint_suppression = True
                                break
                        if joint_suppression:
                            break
                if joint_suppression:
                    break
            if joint_suppression:
                break
        # 同一总量/桶同时含 events 与 users 两组指标，组内 events 与 users 差本身
        # 不代表跨维度；因此上面的跨组检查已覆盖不同维度；若仍需跨指标比较（events vs users
        # 不构成小样本人数）不影响 K 隐私目标。

    total_cells = len(by_name) + len(by_source) + len(top_utm)
    if joint_suppression:
        def _null_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
            return {"events": None, "users": None, "suppressed": True}

        by_name = {k: _null_bucket(v) for k, v in by_name.items()}
        by_source = {k: _null_bucket(v) for k, v in by_source.items()}
        top_utm = [
            {
                "utm_source": b["utm_source"],
                "utm_medium": b["utm_medium"],
                "utm_campaign": b["utm_campaign"],
                **_null_bucket(b),
            }
            for b in top_utm
        ]
        suppressed_cells = total_cells
    totals_suppressed = joint_suppression
    return {
        "range": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "filters": {k: v for k, v in filters.items() if v},
        "min_cohort_size": min_cohort,
        "total_events": None if totals_suppressed else len(events),
        "unique_users": None if totals_suppressed else len({e.anon_id for e in events if e.anon_id}),
        "totals_suppressed": totals_suppressed,
        "joint_suppression": joint_suppression,
        "by_name": by_name,
        "by_source": by_source,
        "top_utm": top_utm,
        "suppressed_cells": suppressed_cells,
    }
