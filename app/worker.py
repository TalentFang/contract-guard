"""独立 worker 进程（Docker Compose 的 worker 服务 / WORKER_INLINE=false 时使用）。

任务队列就是数据库 jobs 表：轮询 status='queued' → 原子抢占为 parsing → process_job。
API 进程在 WORKER_INLINE=true（本地默认）时用 FastAPI BackgroundTasks 内联执行，无需 worker。
"""

from __future__ import annotations

import argparse
import logging
import time

from sqlalchemy import update

from . import db
from .config import Settings, get_settings, validate_runtime_settings
from .models import Job
from .services.pipeline import cleanup_events, cleanup_expired, process_job

logger = logging.getLogger("app.worker")


def _claim_next(settings: Settings) -> tuple[str, int] | None:
    """原子领取一个排队中的任务：仅一个 worker 能把它从 queued 改为 parsing。

    同时带上 revision，避免领取后任务被追加更新时把旧版本结果写回。
    """
    factory = db.get_session_factory()
    with factory() as session:
        candidate = (
            session.query(Job.id, Job.revision)
            .filter(Job.status == "queued")
            .order_by(Job.created_at.asc())
            .limit(1)
            .first()
        )
        if candidate is None:
            return None
        job_id, revision = candidate
        claimed = session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status == "queued",
                Job.revision == revision,
            )
            .values(status="parsing", stage="parsing", progress=10)
        )
        session.commit()
        if claimed.rowcount != 1:
            return None
        return job_id, revision


def run_once(settings: Settings | None = None) -> bool:
    """处理一个排队任务；没有任务返回 False。"""
    settings = settings or get_settings()
    claimed = _claim_next(settings)
    if claimed is None:
        return False
    job_id, revision = claimed
    process_job(job_id, settings, expected_revision=revision)
    return True


def run_forever(
    settings: Settings | None = None,
    max_iterations: int | None = None,
    once: bool = False,
) -> int:
    """worker 主循环；返回处理的任务数。"""
    settings = settings or get_settings()
    validate_runtime_settings(settings)
    settings.ensure_dirs()
    db.init_db()
    # 启动时立即执行一次过期任务/上传文件清理，避免重启前遗留的过期数据滞留到首个周期
    if settings.cleanup_interval_seconds > 0:
        try:
            removed = cleanup_expired(settings)
            if removed:
                logger.info("startup cleanup removed %s expired jobs", removed)
        except Exception:  # noqa: BLE001 —— 启动清理失败不应让 worker 退出，后续周期会重试
            logger.exception("startup cleanup failed")
        try:
            removed_events = cleanup_events(settings)
            if removed_events:
                logger.info("startup cleanup removed %s expired events", removed_events)
        except Exception:  # noqa: BLE001
            logger.exception("startup event cleanup failed")
    poll = max(0.2, settings.worker_poll_seconds)
    processed = 0
    last_cleanup = time.monotonic()
    iterations = 0
    while True:
        iterations += 1
        try:
            while run_once(settings):
                processed += 1
                if once:
                    return processed
            # 周期性清理过期任务（7 天保留期）
            if settings.cleanup_interval_seconds > 0 and (
                time.monotonic() - last_cleanup >= settings.cleanup_interval_seconds
            ):
                removed = cleanup_expired(settings)
                if removed:
                    logger.info("cleanup removed %s expired jobs", removed)
                try:
                    removed_events = cleanup_events(settings)
                    if removed_events:
                        logger.info("cleanup removed %s expired events", removed_events)
                except Exception:  # noqa: BLE001
                    logger.exception("event cleanup failed")
                last_cleanup = time.monotonic()
        except Exception:  # noqa: BLE001 —— 单轮异常不退出 worker
            logger.exception("worker iteration failed")
        if once:
            return processed
        if max_iterations is not None and iterations >= max_iterations:
            return processed
        time.sleep(poll)


def main() -> None:
    parser = argparse.ArgumentParser(description="contract-guard worker（数据库任务表轮询）")
    parser.add_argument("--once", action="store_true", help="处理完当前所有排队任务后退出")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_forever(once=args.once)


if __name__ == "__main__":
    main()
