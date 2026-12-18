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

    # 管理后台与支付
    admin_token: str = "change-me-admin-token"
    allow_mock_payment: bool = True

    # 上传限制
    max_upload_mb: int = 20
    max_pages: int = 20

    # 文本大模型（OpenAI 兼容；无 key 时自动降级为规则-only 模式）
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_timeout_seconds: float = 60.0
    llm_max_input_chars: int = 18000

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

    # 扩展配对
    pairing_code_ttl_seconds: int = 600

    # 微信小程序登录（不配置时走 dev 回落：任意非空 code 换测试 token）
    wx_appid: str = ""
    wx_secret: str = ""

    # CORS（浏览器扩展页面跨域访问 API 需要）
    cors_origins: str = "*"

    def ensure_dirs(self) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
