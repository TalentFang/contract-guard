"""应用配置：全部通过环境变量 / .env 注入，默认值保证本地零配置可运行。"""

from __future__ import annotations

import ipaddress
import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# M2 固定全系统文本上限（v1.1 §3.4）：配置只能收紧，不能放宽超过这两个值。
MAX_TEXT_CHARS = 200000
MAX_BLOCK_CHARS = 50000


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "合同避坑审查"
    version: str = "0.1.0"
    # 运行环境：development（本地/测试零配置）| production（启动强制自检）
    app_env: str = "development"

    # 数据存储：本地默认 SQLite（零配置），Docker Compose 使用 PostgreSQL
    database_url: str = "sqlite+pysqlite:///./data/contract_guard.db"
    upload_dir: Path = Path("./data/uploads")
    retention_days: int = 7
    # 审计日志留存天数（M2 A；清理任务按 UTC 截止时间幂等删除）
    audit_retention_days: int = Field(default=180, ge=1, le=3650)

    # 管理后台与支付（默认关闭模拟支付；ADMIN_TOKEN 留空时管理接口拒绝请求）
    admin_token: str = ""
    allow_mock_payment: bool = False

    # 上传限制（单文件、单任务总大小、单任务文件数、最大页数）
    max_upload_mb: int = 20
    max_total_upload_mb: int = 60
    max_upload_files: int = 20
    max_pages: int = 20
    # 单张图片解析像素上限（防解压炸弹；覆盖尺寸在打开时校验）
    max_image_pixels: int = 50_000_000
    # text_payload 单块与单任务总字符数上限（防超大 JSON 占用内存/模型上下文）
    max_block_chars: int = MAX_BLOCK_CHARS
    max_text_chars: int = MAX_TEXT_CHARS

    # 文本大模型（OpenAI 兼容；无 key 时自动降级为规则-only 模式）
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_timeout_seconds: float = 60.0
    llm_max_input_chars: int = 18000
    llm_max_findings: int = 10
    # opencode go 网关要求的会话路由头（x-opencode-session）；留空则进程内随机生成
    llm_session_id: str = ""

    # 可选视觉模型（扫描件转录兜底）
    vlm_base_url: str = ""
    vlm_api_key: str = ""
    vlm_model: str = "qwen-vl-plus"

    # OCR
    ocr_enabled: bool = True
    ocr_min_text_chars: int = 40
    ocr_dpi: int = 150
    ocr_min_score: float = 0.5

    # 任务 worker
    worker_poll_seconds: float = 1.0
    worker_inline: bool = True
    cleanup_interval_seconds: int = 600

    # 任务配额/并发保护（防匿名刷 OCR/LLM 成本）
    anonymous_jobs_per_hour: int = 5
    jobs_per_user_per_day: int = 30
    max_active_jobs: int = 50
    max_active_jobs_per_user: int = 4

    # 扩展配对
    pairing_code_ttl_seconds: int = 600

    # 通用接口限流（单进程内存计数；多实例部署需替换为共享存储）
    # pair-code 生成与 /auth/pair 共用同一个 20 次/小时/IP 的滑动窗口桶
    rate_limit_pair_per_hour: int = 20
    rate_limit_redeem_per_hour: int = 30
    rate_limit_redeem_fail_per_hour: int = 10
    rate_limit_job_read_per_minute: int = 600
    # export 与 delete 合计 60 次/小时/IP 共用同一桶
    rate_limit_export_delete_per_hour: int = 60
    rate_limit_events_per_minute: int = 120
    # 管理接口（/api/v1/admin/*）全局限流：默认 60 次/分钟/IP，范围 1..1000
    rate_limit_admin_per_minute: int = Field(default=60, ge=1, le=1000)

    # M2 埋点留存/查询/协议配置
    event_retention_days: int = 180
    analytics_min_cohort_size: int = 5
    analytics_funnel_window_days: int = 7
    analytics_anon_rotate_days: int = 180
    # 可选扩展 ID 白名单（逗号分隔，chrome-extension ID 32 位 a-p / moz-extension UUID）；空=仅校验格式
    analytics_extension_ids: str = ""
    events_max_body_bytes: int = 16384
    event_cleanup_batch_size: int = 500

    # 微信小程序登录：未配置 WX_APPID/WX_SECRET 时，仅显式开启 DEV_AUTH_ENABLED 才允许 dev 回落
    wx_appid: str = ""
    wx_secret: str = ""
    dev_auth_enabled: bool = False

    # Docker Compose 的 PostgreSQL 口令（仅用于 production 自检弱口令拦截，应用连接仍用 DATABASE_URL）
    postgres_password: str = ""

    # CORS：默认只允许本地前端开发地址；chrome-extension/moz-extension 由正则单独放行
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # 受信反向代理（逗号分隔 IP/CIDR/主机名）：只有来自这些地址的请求才解析 X-Forwarded-For
    # 默认仅本机；Docker Compose 默认覆盖为 Docker 私网网段
    trusted_proxies: str = "127.0.0.1,::1"

    @field_validator("max_text_chars")
    @classmethod
    def _validate_max_text_chars(cls, value: int) -> int:
        if value < 1 or value > MAX_TEXT_CHARS:
            raise ValueError(f"max_text_chars 必须在 1..{MAX_TEXT_CHARS} 之间")
        return value

    @field_validator("max_block_chars")
    @classmethod
    def _validate_max_block_chars(cls, value: int) -> int:
        if value < 1 or value > MAX_BLOCK_CHARS:
            raise ValueError(f"max_block_chars 必须在 1..{MAX_BLOCK_CHARS} 之间")
        return value

    @model_validator(mode="after")
    def _validate_block_not_over_text(self) -> "Settings":
        if self.max_block_chars > self.max_text_chars:
            raise ValueError("max_block_chars 不能大于 max_text_chars")
        return self

    def ensure_dirs(self) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)


_PLACEHOLDER_ADMIN_TOKENS = {
    "changeme",
    "change-me",
    "change_me",
    "admin",
    "admin-token",
    "token",
    "secret",
    "test-admin",
    "test-token",
    "password",
    "replace-me",
    "your-admin-token",
    "your_admin_token",
    "example",
}


def _looks_placeholder_admin_token(token: str) -> bool:
    value = (token or "").strip().lower()
    if value in _PLACEHOLDER_ADMIN_TOKENS:
        return True
    return any(
        marker in value
        for marker in ("changeme", "change-me", "change_me", "replace-me", "placeholder", "your-admin-token", "example", "test-admin", "<openssl", "openssl rand")
    )


_WEAK_POSTGRES_PASSWORDS = {
    "",
    "postgres",
    "password",
    "passwd",
    "changeme",
    "change-me",
    "contract-change-me",
    "contract_guard",
    "123456",
    "12345678",
}


def _production_violations(settings: Settings) -> list[str]:
    """返回生产环境启动自检不通过项（只写原因，不包含任何密钥/口令值）。"""
    problems: list[str] = []
    if not settings.admin_token or len(settings.admin_token) < 32:
        problems.append("ADMIN_TOKEN 缺失或长度不足 32 字符")
    elif _looks_placeholder_admin_token(settings.admin_token):
        problems.append("ADMIN_TOKEN 仍为占位符/示例值，请改为高随机长串")
    if settings.allow_mock_payment:
        problems.append("ALLOW_MOCK_PAYMENT 在 production 下必须为 false")
    if settings.dev_auth_enabled:
        problems.append("DEV_AUTH_ENABLED 在 production 下必须为 false")
    if not (settings.postgres_password or "").strip() or (
        settings.postgres_password.strip().lower() in _WEAK_POSTGRES_PASSWORDS
    ):
        problems.append("POSTGRES_PASSWORD 缺失或仍为弱默认值")
    origins = [o.strip().lower() for o in settings.cors_origins.split(",") if o.strip()]
    if any(
        o == "*"
        or "*" in o
        or "localhost" in o
        or "127.0.0.1" in o
        or o.endswith("://::1")
        or o.endswith("://[::1]")
        or "://0.0.0.0" in o
        for o in origins
    ) or not origins or any(not o.startswith("https://") for o in origins):
        problems.append("CORS_ORIGINS 必须为显式 HTTPS 生产来源，不能包含 * 或 localhost")
    db_url = (settings.database_url or "").strip().lower()
    if not db_url.startswith("postgresql"):
        problems.append("DATABASE_URL 在 production 下必须使用 PostgreSQL（禁止 SQLite）")
    problems.extend(_analytics_config_problems(settings))
    return problems


def _analytics_config_problems(settings: Settings) -> list[str]:
    """M2 埋点配置范围校验（返回原因，不含任何敏感值）。"""
    checks = [
        ("RATE_LIMIT_ADMIN_PER_MINUTE", settings.rate_limit_admin_per_minute, 1, 1000),
        ("EVENT_RETENTION_DAYS", settings.event_retention_days, 1, 3650),
        ("AUDIT_RETENTION_DAYS", settings.audit_retention_days, 1, 3650),
        ("ANALYTICS_MIN_COHORT_SIZE", settings.analytics_min_cohort_size, 0, 1000),
        ("ANALYTICS_FUNNEL_WINDOW_DAYS", settings.analytics_funnel_window_days, 1, 30),
        ("ANALYTICS_ANON_ROTATE_DAYS", settings.analytics_anon_rotate_days, 1, 3650),
        ("EVENTS_MAX_BODY_BYTES", settings.events_max_body_bytes, 1024, 65536),
        ("EVENT_CLEANUP_BATCH_SIZE", settings.event_cleanup_batch_size, 1, 5000),
    ]
    problems: list[str] = []
    for name, value, low, high in checks:
        if not isinstance(value, int) or value < low or value > high:
            problems.append(f"{name} 超出允许范围 {low}..{high}")
    ext_ids = [x.strip().lower() for x in (settings.analytics_extension_ids or "").split(",") if x.strip()]
    import re as _re
    for ext_id in ext_ids:
        if _re.fullmatch(r"[a-p]{32}", ext_id) is None and _re.fullmatch(r"[0-9a-f-]{36}", ext_id) is None:
            problems.append("ANALYTICS_EXTENSION_IDS 含非法扩展 ID")
            break
    return problems


logger = logging.getLogger(__name__)


def _is_wide_trusted_proxy(entry: str) -> bool:
    """判断 TRUSTED_PROXIES 条目是否是过宽的网段（非回环且前缀 < /24）。"""
    raw = (entry or "").strip()
    if not raw:
        return False
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        # 主机名条目按单机处理，不视为宽网段
        return False
    if net.is_loopback:
        return False
    return net.prefixlen < 24


def _production_warnings(settings: Settings) -> list[str]:
    """生产启动告警项（仅告警不阻断启动；不包含任何密钥值）。"""
    warnings: list[str] = []
    entries = [e.strip() for e in (settings.trusted_proxies or "").split(",") if e.strip()]
    if any(_is_wide_trusted_proxy(e) for e in entries):
        warnings.append("TRUSTED_PROXIES 包含宽网段，建议收敛为反向代理固定 IP")
    if not (settings.wx_appid and settings.wx_secret):
        warnings.append("WX_APPID/WX_SECRET 未配置，微信登录将不可用")
    if not (settings.llm_api_key or "").strip():
        warnings.append("LLM_API_KEY 未配置，模型补充审查不可用（仅规则引擎模式）")
    if settings.analytics_min_cohort_size <= 0:
        warnings.append("ANALYTICS_MIN_COHORT_SIZE 未开启，埋点查询可能暴露小样本")
    return warnings


def validate_runtime_settings(settings: Settings | None = None) -> None:
    """生产启动自检：APP_ENV=production 时任一不安全配置即 fail-fast；错误不含值。"""
    settings = settings or get_settings()
    env = (settings.app_env or "development").strip().lower()
    if env not in {"development", "test", "production"}:
        raise RuntimeError(
            "APP_ENV 配置无效：仅支持 development、test、production"
        )
    if env != "production":
        return
    problems = _production_violations(settings)
    if problems:
        raise RuntimeError(
            "APP_ENV=production 启动自检失败："
            + "；".join(problems)
            + "。请检查服务器环境变量配置。"
        )
    for item in _production_warnings(settings):
        logger.warning("APP_ENV=production 启动告警：%s", item)


@lru_cache
def get_settings() -> Settings:
    return Settings()
