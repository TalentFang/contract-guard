"""管理端鉴权辅助：校验 ADMIN_TOKEN（不记录/回显口令）。"""

from __future__ import annotations

import secrets

from fastapi import HTTPException

from .config import Settings


def verify_admin_token(settings: Settings, supplied_token: str) -> None:
    """未配置 ADMIN_TOKEN → 503；缺失/错误 → 401（常量时间比较）。"""
    if not settings.admin_token:
        raise HTTPException(503, "管理端未配置 ADMIN_TOKEN")
    if not supplied_token or not secrets.compare_digest(
        supplied_token.encode("utf-8"), settings.admin_token.encode("utf-8")
    ):
        raise HTTPException(401, "管理口令不正确")
