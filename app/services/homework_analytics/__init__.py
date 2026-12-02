"""Homework Intelligence Analytics service package."""

from app.services.homework_analytics.analytics import (
    NormalizedHomeworkRecord,
    analyze_homework_workload,
    calculate_homework_consistency,
    calculate_homework_performance_trend,
    detect_repeated_low_scores,
    detect_sudden_learning_change,
    get_ist_today,
    normalize_homework_records,
    resolve_historical_period,
    resolve_weekly_period,
)
from app.services.homework_analytics.reports import (
    generate_historical_homework_report,
    generate_teacher_homework_view,
    generate_weekly_homework_report,
)
from app.services.homework_analytics.repository import (
    fetch_class_homework_averages,
    fetch_student_homework_records,
    fetch_student_identity,
)

__all__ = [
    "NormalizedHomeworkRecord",
    "analyze_homework_workload",
    "calculate_homework_consistency",
    "calculate_homework_performance_trend",
    "detect_repeated_low_scores",
    "detect_sudden_learning_change",
    "fetch_class_homework_averages",
    "fetch_student_homework_records",
    "fetch_student_identity",
    "generate_historical_homework_report",
    "generate_teacher_homework_view",
    "generate_weekly_homework_report",
    "get_ist_today",
    "normalize_homework_records",
    "resolve_historical_period",
    "resolve_weekly_period",
]
