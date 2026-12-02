"""Centralized, configurable thresholds for the Homework Intelligence Analytics module.

All analytical thresholds, window lengths, and confidence criteria are defined here
and may be overridden via environment variables without modifying business logic.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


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


@dataclass(frozen=True)
class HomeworkAnalyticsConfig:
    """Immutable configuration governing all Homework Intelligence Analytics calculations."""

    # Timezone used for all date boundaries and current-week calculations
    timezone: str = "Asia/Kolkata"

    # Score scale rules (`points = 0` is unmarked and excluded from score averages)
    min_valid_score: int = 1
    max_valid_score: int = 5
    low_score_max: int = 2  # Scores of 1 or 2 out of 5 are treated as low scores

    # Date window defaults
    historical_lookback_days: int = 60
    max_custom_range_days: int = 365

    # Function 1: Homework Performance Trend
    trend_recent_window_days: int = 7  # Latest 1 week (7 days) for new week trend
    trend_previous_window_days: int = 30  # Previous 1 month (30 days) baseline comparison
    trend_change_threshold_pct: float = 15.0  # >= 15 percentage points => improving/declining
    trend_min_marked_per_period: int = 2  # Minimum marked items in each comparison window

    # Function 2: Repeated Low Score Alert
    repeated_low_consecutive_threshold: int = 3  # 3+ consecutive marked low scores
    repeated_low_subject_threshold: int = 3  # 3+ low scores in the same subject
    repeated_low_multi_subject_min_subjects: int = 2  # Low scores across >= 2 subjects
    repeated_low_multi_subject_min_total: int = 4  # Minimum total low scores for multi-subject alert
    repeated_low_min_marked: int = 3  # Minimum marked homework to assess low-score patterns

    # Function 3: Homework Consistency
    consistency_low_coverage_pct: float = 50.0  # Below this => marking coverage limits analysis
    consistency_high_coverage_pct: float = 75.0
    consistency_long_gap_days: int = 14
    consistency_moderate_gap_days: int = 7

    # Function 4: Sudden Learning Change
    sudden_change_window_days: int = 7  # Latest 7 days vs previous 7 days
    sudden_change_threshold_pct: float = 15.0  # >= 15 percentage points => significant change
    sudden_change_min_marked_per_period: int = 2

    # Function 5: Homework Workload & Overload Signal
    workload_multi_assignment_day_threshold: int = 2  # >= 2 assignments due on one day
    workload_3day_cluster_threshold: int = 4  # >= 4 assignments due within 3 consecutive days
    workload_increase_threshold_pct: float = 30.0  # >= 30% above student's historical weekly average
    workload_performance_drop_pct: float = 10.0  # >= 10 percentage points drop during high workload
    workload_min_marked_for_drop: int = 2  # Minimum marked items in high-workload window

    # Data quality & confidence thresholds
    confidence_high_min_marked: int = 8
    confidence_high_min_coverage_pct: float = 75.0
    confidence_medium_min_marked: int = 3
    confidence_medium_min_coverage_pct: float = 50.0


def load_homework_analytics_config() -> HomeworkAnalyticsConfig:
    """Build HomeworkAnalyticsConfig from environment variables with safe defaults."""
    return HomeworkAnalyticsConfig(
        timezone=os.getenv("HW_ANALYTICS_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata",
        min_valid_score=max(1, _parse_int_env("HW_ANALYTICS_MIN_VALID_SCORE", 1)),
        max_valid_score=max(1, _parse_int_env("HW_ANALYTICS_MAX_VALID_SCORE", 5)),
        low_score_max=max(1, _parse_int_env("HW_ANALYTICS_LOW_SCORE_MAX", 2)),
        historical_lookback_days=max(
            14, _parse_int_env("HW_ANALYTICS_HISTORICAL_LOOKBACK_DAYS", 60)
        ),
        max_custom_range_days=max(
            60, _parse_int_env("HW_ANALYTICS_MAX_CUSTOM_RANGE_DAYS", 365)
        ),
        trend_recent_window_days=max(
            3, _parse_int_env("HW_ANALYTICS_TREND_RECENT_WINDOW_DAYS", 7)
        ),
        trend_previous_window_days=max(
            7, _parse_int_env("HW_ANALYTICS_TREND_PREVIOUS_WINDOW_DAYS", 30)
        ),
        trend_change_threshold_pct=max(
            1.0, _parse_float_env("HW_ANALYTICS_TREND_CHANGE_THRESHOLD_PCT", 15.0)
        ),
        trend_min_marked_per_period=max(
            1, _parse_int_env("HW_ANALYTICS_TREND_MIN_MARKED_PER_PERIOD", 2)
        ),
        repeated_low_consecutive_threshold=max(
            2, _parse_int_env("HW_ANALYTICS_REPEATED_LOW_CONSECUTIVE_THRESHOLD", 3)
        ),
        repeated_low_subject_threshold=max(
            2, _parse_int_env("HW_ANALYTICS_REPEATED_LOW_SUBJECT_THRESHOLD", 3)
        ),
        repeated_low_multi_subject_min_subjects=max(
            2, _parse_int_env("HW_ANALYTICS_REPEATED_LOW_MULTI_SUBJECT_MIN_SUBJECTS", 2)
        ),
        repeated_low_multi_subject_min_total=max(
            2, _parse_int_env("HW_ANALYTICS_REPEATED_LOW_MULTI_SUBJECT_MIN_TOTAL", 4)
        ),
        repeated_low_min_marked=max(
            1, _parse_int_env("HW_ANALYTICS_REPEATED_LOW_MIN_MARKED", 3)
        ),
        consistency_low_coverage_pct=max(
            0.0, min(100.0, _parse_float_env("HW_ANALYTICS_CONSISTENCY_LOW_COVERAGE_PCT", 50.0))
        ),
        consistency_high_coverage_pct=max(
            0.0, min(100.0, _parse_float_env("HW_ANALYTICS_CONSISTENCY_HIGH_COVERAGE_PCT", 75.0))
        ),
        consistency_long_gap_days=max(
            2, _parse_int_env("HW_ANALYTICS_CONSISTENCY_LONG_GAP_DAYS", 14)
        ),
        consistency_moderate_gap_days=max(
            1, _parse_int_env("HW_ANALYTICS_CONSISTENCY_MODERATE_GAP_DAYS", 7)
        ),
        sudden_change_window_days=max(
            2, _parse_int_env("HW_ANALYTICS_SUDDEN_CHANGE_WINDOW_DAYS", 7)
        ),
        sudden_change_threshold_pct=max(
            1.0, _parse_float_env("HW_ANALYTICS_SUDDEN_CHANGE_THRESHOLD_PCT", 15.0)
        ),
        sudden_change_min_marked_per_period=max(
            1, _parse_int_env("HW_ANALYTICS_SUDDEN_CHANGE_MIN_MARKED_PER_PERIOD", 2)
        ),
        workload_multi_assignment_day_threshold=max(
            2, _parse_int_env("HW_ANALYTICS_WORKLOAD_MULTI_DAY_THRESHOLD", 2)
        ),
        workload_3day_cluster_threshold=max(
            2, _parse_int_env("HW_ANALYTICS_WORKLOAD_3DAY_CLUSTER_THRESHOLD", 4)
        ),
        workload_increase_threshold_pct=max(
            5.0, _parse_float_env("HW_ANALYTICS_WORKLOAD_INCREASE_THRESHOLD_PCT", 30.0)
        ),
        workload_performance_drop_pct=max(
            1.0, _parse_float_env("HW_ANALYTICS_WORKLOAD_PERFORMANCE_DROP_PCT", 10.0)
        ),
        workload_min_marked_for_drop=max(
            1, _parse_int_env("HW_ANALYTICS_WORKLOAD_MIN_MARKED_FOR_DROP", 2)
        ),
        confidence_high_min_marked=max(
            1, _parse_int_env("HW_ANALYTICS_CONFIDENCE_HIGH_MIN_MARKED", 8)
        ),
        confidence_high_min_coverage_pct=max(
            0.0, min(100.0, _parse_float_env("HW_ANALYTICS_CONFIDENCE_HIGH_MIN_COVERAGE_PCT", 75.0))
        ),
        confidence_medium_min_marked=max(
            1, _parse_int_env("HW_ANALYTICS_CONFIDENCE_MEDIUM_MIN_MARKED", 3)
        ),
        confidence_medium_min_coverage_pct=max(
            0.0, min(100.0, _parse_float_env("HW_ANALYTICS_CONFIDENCE_MEDIUM_MIN_COVERAGE_PCT", 50.0))
        ),
    )
