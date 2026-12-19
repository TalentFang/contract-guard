"""应用配置：全部通过环境变量 / .env 注入，默认值保证本地零配置可运行。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "合同避坑审查"
    version: str = "0.1.0"

    # 数据存储：本地默认 SQLite（零配置），Docker Compose 使用 PostgreSQL
    database_url: str = "sqlite+pysqlite:///./data/contract_guard.db"
    upload_dir: Path = Path("./data/uploads")
    retention_days: int = 7

    # 管理后台与支付（默认关闭模拟支付；ADMIN_TOKEN 留空时管理接口拒绝请求）
    admin_token: str = ""
    allow_mock_payment: bool = False

    # 上传限制（单文件、单任务总大小、单任务文件数、最大页数）
    max_upload_mb: int = 20
    max_total_upload_mb: int = 60
    max_upload_files: int = 20
    max_pages: int = 20
    # text_payload 单块与单任务总字符数上限（防超大 JSON 占用内存/模型上下文）
    max_block_chars: int = 50000
    max_text_chars: int = 200000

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

    # 微信小程序登录：未配置 WX_APPID/WX_SECRET 时，仅显式开启 DEV_AUTH_ENABLED 才允许 dev 回落
    wx_appid: str = ""
    wx_secret: str = ""
    dev_auth_enabled: bool = False

    # CORS：默认只允许本地前端开发地址；chrome-extension/moz-extension 由正则单独放行
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # 受信反向代理（逗号分隔 IP/CIDR/主机名）：只有来自这些地址的请求才解析 X-Forwarded-For
    # 默认仅本机；Docker Compose 默认覆盖为 Docker 私网网段
    trusted_proxies: str = "127.0.0.1,::1"

    def ensure_dirs(self) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
