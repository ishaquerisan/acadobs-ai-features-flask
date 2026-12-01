"""Automatic Monthly Teacher Performance Scoring Scheduler with Distributed Locking.

Schedule:
- Runs on Day 1 of every month at 00:20 local time (`Asia/Kolkata` default, configurable).
- Calculates monthly snapshots for the previous calendar month.
- Uses MySQL `GET_LOCK` + `performance_scoring_job_runs` audit rows so multi-worker deployments
  never run duplicate jobs.
"""

from __future__ import annotations

import logging
import os
import socket
from datetime import date, datetime
from typing import Any, Callable, Dict, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import (
    TeacherScoringConfig,
    load_teacher_scoring_config,
)
from app.database.connection import SessionLocal
from app.services.performance_scoring.academic_year import previous_month_first_day
from app.services.performance_scoring.scheduler import (
    _create_job_run_record,
    _finalize_job_run_record,
    distributed_job_lock,
)
from app.services.teacher_performance_scoring.snapshot_service import (
    generate_all_active_schools_teacher_scores,
)

try:
    from apscheduler.schedulers.background import BackgroundScheduler  # type: ignore
    from apscheduler.triggers.cron import CronTrigger  # type: ignore
except ImportError:  # pragma: no cover
    BackgroundScheduler = None  # type: ignore
    CronTrigger = None  # type: ignore

logger = logging.getLogger(__name__)

_teacher_scheduler_instance: Any = None
_TEACHER_MONTHLY_JOB_ID = "monthly_teacher_performance_scoring"


def _worker_identifier() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def run_monthly_teacher_scoring_job(
    session_factory: Callable[[], Session] = SessionLocal,
    score_month: Optional[date] = None,
    force_recalculate: bool = False,
    config: Optional[TeacherScoringConfig] = None,
) -> Dict[str, Any]:
    """Execute the monthly teacher performance scoring job across all active schools."""
    cfg = config or load_teacher_scoring_config()
    tz = ZoneInfo(cfg.scheduler_timezone)

    if score_month is None:
        local_today = datetime.now(tz).date()
        target_month = previous_month_first_day(local_today)
    else:
        target_month = score_month.replace(day=1)

    job_key = f"acadobs:monthly_teacher_perf:{target_month.isoformat()}"
    logger.info(
        "Monthly teacher performance scoring triggered by worker=%s for score_month=%s",
        _worker_identifier(),
        target_month.isoformat(),
    )

    with distributed_job_lock(
        session_factory=session_factory,
        lock_name=job_key,
        timeout_seconds=cfg.scheduler_lock_timeout_seconds,
    ) as acquired:
        if not acquired:
            logger.info(
                "Skipping monthly teacher scoring job for %s: another worker holds lock %s",
                target_month.isoformat(),
                job_key,
            )
            return {
                "status": "skipped_locked",
                "job_key": job_key,
                "score_month": target_month.isoformat(),
                "worker_id": _worker_identifier(),
            }

        run_id = _create_job_run_record(
            session_factory=session_factory,
            job_key=job_key,
            score_month=target_month,
            trigger_type="scheduled",
            status="running",
        )

        try:
            summary = generate_all_active_schools_teacher_scores(
                session_factory=session_factory,
                score_month=target_month,
                force_recalculate=force_recalculate,
                config=cfg,
            )
            final_status = (
                "partial_failure" if summary["failed_schools_count"] > 0 else "completed"
            )
            _finalize_job_run_record(
                session_factory=session_factory,
                run_id=run_id,
                status=final_status,
                summary=summary,
            )
            logger.info(
                "Monthly teacher scoring finished (%s) for %s: succeeded=%s failed=%s",
                final_status,
                target_month.isoformat(),
                summary["succeeded_schools"],
                summary["failed_schools_count"],
            )
            return {"status": final_status, "job_key": job_key, **summary}
        except Exception as exc:
            logger.exception(
                "Unhandled failure during monthly teacher scoring job for %s", target_month
            )
            _finalize_job_run_record(
                session_factory=session_factory,
                run_id=run_id,
                status="failed",
                error_message=str(exc),
            )
            raise


def start_teacher_performance_scheduler(
    config: Optional[TeacherScoringConfig] = None,
) -> Any:
    """Start the APScheduler cron job for monthly teacher performance snapshots."""
    global _teacher_scheduler_instance
    cfg = config or load_teacher_scoring_config()

    if not cfg.scheduler_enabled:
        logger.info("Monthly teacher performance scoring scheduler is disabled by configuration")
        return None

    if BackgroundScheduler is None or CronTrigger is None:
        logger.warning(
            "APScheduler is not installed; automatic monthly teacher scoring scheduler will not start."
        )
        return None

    if _teacher_scheduler_instance is not None and getattr(
        _teacher_scheduler_instance, "running", False
    ):
        return _teacher_scheduler_instance

    tz = ZoneInfo(cfg.scheduler_timezone)
    scheduler = BackgroundScheduler(timezone=tz)
    trigger = CronTrigger(
        day=cfg.scheduler_day_of_month,
        hour=cfg.scheduler_hour,
        minute=cfg.scheduler_minute,
        timezone=tz,
    )
    scheduler.add_job(
        run_monthly_teacher_scoring_job,
        trigger=trigger,
        id=_TEACHER_MONTHLY_JOB_ID,
        name="Monthly Teacher Performance Scoring Snapshot Job",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.start()
    _teacher_scheduler_instance = scheduler

    job = scheduler.get_job(_TEACHER_MONTHLY_JOB_ID)
    logger.info(
        "Started monthly teacher performance scheduler (day=%s %02d:%02d %s, next_run=%s)",
        cfg.scheduler_day_of_month,
        cfg.scheduler_hour,
        cfg.scheduler_minute,
        cfg.scheduler_timezone,
        getattr(job, "next_run_time", None),
    )
    return scheduler


def shutdown_teacher_performance_scheduler() -> None:
    """Gracefully shut down the teacher performance background scheduler."""
    global _teacher_scheduler_instance
    if _teacher_scheduler_instance is not None:
        try:
            if getattr(_teacher_scheduler_instance, "running", False):
                _teacher_scheduler_instance.shutdown(wait=False)
                logger.info("Monthly teacher performance scoring scheduler stopped")
        finally:
            _teacher_scheduler_instance = None


def get_teacher_scheduler_status() -> Dict[str, Any]:
    """Return diagnostic status of the teacher scoring scheduler."""
    if _teacher_scheduler_instance is None or not getattr(
        _teacher_scheduler_instance, "running", False
    ):
        return {"running": False, "next_run_time": None}
    job = _teacher_scheduler_instance.get_job(_TEACHER_MONTHLY_JOB_ID)
    return {
        "running": True,
        "job_id": _TEACHER_MONTHLY_JOB_ID,
        "next_run_time": str(getattr(job, "next_run_time", None)) if job else None,
    }
