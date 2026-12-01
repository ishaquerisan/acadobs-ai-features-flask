"""Centralized, configurable scoring rules for the Monthly Teacher Performance Scoring System."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, Optional


TEACHER_CALCULATION_VERSION = "1.0.0"

# Authoritative weightage table & formula (total = 1.00 / 100%)
DEFAULT_TEACHER_COMPONENT_WEIGHTS: Dict[str, float] = {
    "academic": 0.25,
    "homework": 0.15,
    "attendance": 0.05,
    "student_progress": 0.10,
    "parent_communication": 0.10,
    "professional_attendance": 0.10,
    "duty": 0.10,
    "achievement": 0.10,
    "app_engagement": 0.05,
}

DEFAULT_TEACHER_ACADEMIC_METRIC_WEIGHTS: Dict[str, float] = {
    "completeness": 0.40,
    "accuracy": 0.20,
    "timeliness": 0.20,
    "exam_fulfillment": 0.20,
}

DEFAULT_TEACHER_HOMEWORK_METRIC_WEIGHTS: Dict[str, float] = {
    "targeting": 0.25,
    "timeliness": 0.25,
    "review": 0.35,
    "alignment": 0.15,
}

DEFAULT_TEACHER_ATTENDANCE_METRIC_WEIGHTS: Dict[str, float] = {
    "completeness": 0.45,
    "timeliness": 0.35,
    "coverage": 0.20,
}

DEFAULT_TEACHER_PROGRESS_METRIC_WEIGHTS: Dict[str, float] = {
    "student_coverage": 0.40,
    "indicator_completeness": 0.35,
    "documentation_quality": 0.25,
}

DEFAULT_TEACHER_COMMUNICATION_METRIC_WEIGHTS: Dict[str, float] = {
    "query_response_rate": 0.45,
    "response_timeliness": 0.30,
    "documentation_quality": 0.25,
}

DEFAULT_TEACHER_PROFESSIONAL_ATTENDANCE_WEIGHTS: Dict[str, float] = {
    "presence": 0.75,
    "punctuality": 0.25,
}

DEFAULT_TEACHER_ENGAGEMENT_METRIC_WEIGHTS: Dict[str, float] = {
    "active_day_consistency": 0.45,
    "domain_adoption": 0.35,
    "task_responsiveness": 0.20,
}


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _parse_weights_env(name: str, default: Dict[str, float]) -> Dict[str, float]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return dict(default)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            result = dict(default)
            for key in default:
                if key in parsed and float(parsed[key]) >= 0:
                    result[key] = float(parsed[key])
            if sum(result.values()) > 0:
                return result
    except (ValueError, TypeError):
        pass
    return dict(default)


@dataclass(frozen=True)
class TeacherScoringConfig:
    """Immutable configuration object governing teacher performance scoring and scheduling."""

    calculation_version: str = TEACHER_CALCULATION_VERSION

    # Overall component weights (sum to 1.0)
    component_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_COMPONENT_WEIGHTS)
    )

    # Minimum sum of available base weights required to compute a fair overall score.
    # Below this threshold, status is set to 'insufficient_data' and overall_score is None.
    min_available_weight_threshold: float = 0.15

    # Component A: Academic & assessment responsibilities (25%)
    academic_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_ACADEMIC_METRIC_WEIGHTS)
    )
    academic_timely_grace_days: int = 7
    academic_moderate_grace_days: int = 14

    # Component B: Homework management (15%)
    homework_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_HOMEWORK_METRIC_WEIGHTS)
    )
    homework_penalize_missing_records: bool = False

    # Component C: Attendance management (5%)
    attendance_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_ATTENDANCE_METRIC_WEIGHTS)
    )
    attendance_same_day_score: float = 100.0
    attendance_next_day_score: float = 75.0
    attendance_late_entry_score: float = 50.0

    # Component D: Student progress monitoring (10%)
    progress_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_PROGRESS_METRIC_WEIGHTS)
    )

    # Component E: Parent communication (10%)
    communication_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_COMMUNICATION_METRIC_WEIGHTS)
    )
    communication_fast_reply_hours: float = 24.0
    communication_moderate_reply_hours: float = 48.0
    communication_slow_reply_hours: float = 72.0

    # Component F: Professional attendance (10%)
    professional_attendance_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_PROFESSIONAL_ATTENDANCE_WEIGHTS)
    )
    teacher_late_attendance_credit: float = 0.85
    teacher_half_day_credit: float = 0.50
    teacher_check_in_grace_minutes: int = 10
    apply_approved_teacher_leave_requests: bool = True

    # Component G: Assigned duty completion (10%)
    duty_on_time_score: float = 100.0
    duty_late_score: float = 70.0
    duty_overdue_score: float = 0.0

    # Component H: Achievement recording (10%)
    achievement_penalize_zero_records: bool = False
    achievement_require_school_activity_for_zero: bool = True
    achievement_core_points: float = 40.0
    achievement_description_full_points: float = 20.0
    achievement_description_partial_points: float = 10.0
    achievement_awarding_body_points: float = 15.0
    achievement_linkage_points: float = 20.0
    achievement_proof_or_remarks_points: float = 5.0

    # Component I: Application engagement (5%)
    engagement_metric_weights: Dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TEACHER_ENGAGEMENT_METRIC_WEIGHTS)
    )

    # Academic year fallback
    fallback_education_year_start: Optional[str] = None

    # Batch processing & scheduler configuration
    teacher_batch_size: int = 100
    scheduler_enabled: bool = True
    scheduler_timezone: str = "Asia/Kolkata"
    scheduler_day_of_month: int = 1
    scheduler_hour: int = 0
    scheduler_minute: int = 20
    scheduler_lock_timeout_seconds: int = 5
    scheduler_max_retries: int = 2
    scheduler_retry_delay_seconds: int = 30


def load_teacher_scoring_config() -> TeacherScoringConfig:
    """Build TeacherScoringConfig from environment variables with safe defaults."""
    fallback_edu_start = os.getenv("EDUCATION_YEAR_START")
    if fallback_edu_start is not None:
        fallback_edu_start = fallback_edu_start.strip() or None

    late_credit = _parse_float_env("TEACHER_SCORING_LATE_ATTENDANCE_CREDIT", 0.85)
    late_credit = max(0.0, min(1.0, late_credit))

    half_day_credit = _parse_float_env("TEACHER_SCORING_HALF_DAY_CREDIT", 0.50)
    half_day_credit = max(0.0, min(1.0, half_day_credit))

    min_weight = _parse_float_env("TEACHER_SCORING_MIN_AVAILABLE_WEIGHT", 0.15)
    min_weight = max(0.01, min(1.0, min_weight))

    return TeacherScoringConfig(
        calculation_version=os.getenv(
            "TEACHER_SCORING_CALCULATION_VERSION", TEACHER_CALCULATION_VERSION
        ).strip()
        or TEACHER_CALCULATION_VERSION,
        component_weights=_parse_weights_env(
            "TEACHER_SCORING_COMPONENT_WEIGHTS", DEFAULT_TEACHER_COMPONENT_WEIGHTS
        ),
        min_available_weight_threshold=min_weight,
        academic_timely_grace_days=max(
            0, _parse_int_env("TEACHER_SCORING_ACADEMIC_TIMELY_GRACE_DAYS", 7)
        ),
        academic_moderate_grace_days=max(
            1, _parse_int_env("TEACHER_SCORING_ACADEMIC_MODERATE_GRACE_DAYS", 14)
        ),
        homework_penalize_missing_records=_parse_bool_env(
            "TEACHER_SCORING_HOMEWORK_PENALIZE_MISSING", False
        ),
        teacher_late_attendance_credit=late_credit,
        teacher_half_day_credit=half_day_credit,
        teacher_check_in_grace_minutes=max(
            0, _parse_int_env("TEACHER_SCORING_CHECK_IN_GRACE_MINUTES", 10)
        ),
        apply_approved_teacher_leave_requests=_parse_bool_env(
            "TEACHER_SCORING_APPLY_APPROVED_LEAVE_REQUESTS", True
        ),
        duty_on_time_score=_parse_float_env("TEACHER_SCORING_DUTY_ON_TIME_SCORE", 100.0),
        duty_late_score=_parse_float_env("TEACHER_SCORING_DUTY_LATE_SCORE", 70.0),
        duty_overdue_score=_parse_float_env("TEACHER_SCORING_DUTY_OVERDUE_SCORE", 0.0),
        achievement_require_school_activity_for_zero=_parse_bool_env(
            "TEACHER_SCORING_ACHIEVEMENT_REQUIRE_SCHOOL_ACTIVITY", True
        ),
        fallback_education_year_start=fallback_edu_start,
        teacher_batch_size=max(10, _parse_int_env("TEACHER_SCORING_BATCH_SIZE", 100)),
        scheduler_enabled=_parse_bool_env("TEACHER_PERFORMANCE_SCHEDULER_ENABLED", True),
        scheduler_timezone=os.getenv(
            "TEACHER_PERFORMANCE_SCHEDULER_TIMEZONE",
            os.getenv("PERFORMANCE_SCHEDULER_TIMEZONE", "Asia/Kolkata"),
        ).strip()
        or "Asia/Kolkata",
        scheduler_day_of_month=max(
            1, min(28, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_DAY", 1))
        ),
        scheduler_hour=max(
            0, min(23, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_HOUR", 0))
        ),
        scheduler_minute=max(
            0, min(59, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_MINUTE", 20))
        ),
        scheduler_lock_timeout_seconds=max(
            1, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_LOCK_TIMEOUT", 5)
        ),
        scheduler_max_retries=max(
            0, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_MAX_RETRIES", 2)
        ),
        scheduler_retry_delay_seconds=max(
            1, _parse_int_env("TEACHER_PERFORMANCE_SCHEDULER_RETRY_DELAY_SECONDS", 30)
        ),
    )
