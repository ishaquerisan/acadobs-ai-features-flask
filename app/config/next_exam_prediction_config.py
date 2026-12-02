"""Centralized, configurable rules for Student Subject-Wise Next Exam Mark Prediction."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


PREDICTION_CALCULATION_VERSION = "1.0.0"

# Default component weights (must sum to 1.0).
# Regular internal assessments intentionally carry the highest weight (50%).
DEFAULT_PREDICTION_WEIGHTS: Dict[str, float] = {
    "main_exam": 0.35,
    "regular_internal": 0.50,
    "homework": 0.15,
}

# Case-insensitive keywords matched with word boundaries on `internal_marks.internal_name`
# when `exam_id IS NOT NULL` to identify Main/Term examinations.
DEFAULT_PREDICTION_MAIN_TERM_KEYWORDS: Tuple[str, ...] = (
    "main",
    "term",
    "main exam",
    "term exam",
    "term 1",
    "term 2",
    "term 3",
    "midterm",
    "mid-term",
    "mid term",
    "final term",
    "half yearly",
    "half-yearly",
    "annual",
)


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


def _parse_keywords_env(name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    items = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    return items or default


@dataclass(frozen=True)
class NextExamPredictionConfig:
    """Immutable configuration governing next-exam mark predictions and scheduling."""

    calculation_version: str = PREDICTION_CALCULATION_VERSION

    # Component weights (must be positive; regular_internal is highest priority)
    main_exam_weight: float = DEFAULT_PREDICTION_WEIGHTS["main_exam"]
    regular_internal_weight: float = DEFAULT_PREDICTION_WEIGHTS["regular_internal"]
    homework_weight: float = DEFAULT_PREDICTION_WEIGHTS["homework"]

    # Main/Term classification keywords for `internal_marks.internal_name` when `exam_id IS NOT NULL`
    main_term_keywords: Tuple[str, ...] = DEFAULT_PREDICTION_MAIN_TERM_KEYWORDS

    # Examination absence policy for `marks.status != 'present'`:
    # - 'exclude': absent marks are excluded (default Acadobs convention)
    # - 'zero': count recorded absent marks as 0 obtained marks
    absent_mark_policy: str = "exclude"

    # Recency weighting for regular internal assessments (ordered oldest -> newest):
    # Weight for index i (0-based) is `1.0 + (i * internal_recency_step)`.
    # Set to 0.0 for an unweighted simple average; default 0.25 gives newer assessments
    # smoothly higher influence without distorting small sample sizes.
    internal_recency_step: float = 0.25

    # Homework rubric maximum points (verified from Acadobs `homework_assignments.points`: 1..5, 0 = unmarked)
    homework_max_points: Optional[float] = 5.0
    # Valid minimum score for teacher-reviewed homework points (0 is DB default = unmarked)
    homework_min_reviewed_points: float = 1.0
    # Optional blend weight for completion rate when reviewed homework exists (default 0.0 = pure reviewed points)
    homework_completion_blend_weight: float = 0.0

    # Percentage-point threshold within which a change is classified as 'stable'
    trend_stable_threshold: float = 2.0
    progress_stable_threshold: float = 2.0

    # Fallback academic year start from environment (used only if `schools.education_year_start` is NULL)
    fallback_education_year_start: Optional[str] = None

    # Timezone and fallback scheduler settings
    timezone: str = "Asia/Kolkata"
    scheduler_enabled: bool = True
    scheduler_hour: int = 1
    scheduler_minute: int = 30
    scheduler_lock_timeout_seconds: int = 5

    @property
    def component_weights(self) -> Dict[str, float]:
        return {
            "main_exam": self.main_exam_weight,
            "regular_internal": self.regular_internal_weight,
            "homework": self.homework_weight,
        }

    def compile_main_term_patterns(self) -> List[re.Pattern[str]]:
        """Compile word-boundary case-insensitive regex patterns for Main/Term classification."""
        patterns: List[re.Pattern[str]] = []
        for kw in self.main_term_keywords:
            cleaned = kw.strip()
            if not cleaned:
                continue
            escaped = re.escape(cleaned).replace(r"\ ", r"[\s\-_]+")
            patterns.append(re.compile(rf"(?i)\b{escaped}\b"))
        return patterns

    def is_main_term_exam(self, exam_id: Optional[int], internal_name: Optional[str]) -> bool:
        """Return True iff `exam_id IS NOT NULL` and `internal_name` matches configured Main/Term rules."""
        if exam_id is None:
            return False
        name = (internal_name or "").strip()
        if not name:
            return False
        return any(pattern.search(name) is not None for pattern in self.compile_main_term_patterns())


def load_next_exam_prediction_config() -> NextExamPredictionConfig:
    """Build NextExamPredictionConfig from environment variables with safe defaults."""
    absent_policy = os.getenv("PREDICTION_ABSENT_MARK_POLICY", "exclude").strip().lower()
    if absent_policy not in ("exclude", "zero"):
        absent_policy = "exclude"

    hw_max_raw = os.getenv("PREDICTION_HOMEWORK_MAX_POINTS", "5.0").strip()
    hw_max: Optional[float]
    if hw_max_raw.lower() in ("none", "null", ""):
        hw_max = None
    else:
        try:
            parsed = float(hw_max_raw)
            hw_max = parsed if parsed > 0 else None
        except ValueError:
            hw_max = 5.0

    main_w = max(0.0, _parse_float_env("PREDICTION_WEIGHT_MAIN_EXAM", 0.35))
    internal_w = max(0.0, _parse_float_env("PREDICTION_WEIGHT_REGULAR_INTERNAL", 0.50))
    hw_w = max(0.0, _parse_float_env("PREDICTION_WEIGHT_HOMEWORK", 0.15))
    if (main_w + internal_w + hw_w) <= 0:
        main_w, internal_w, hw_w = 0.35, 0.50, 0.15

    fallback_edu_start = os.getenv("EDUCATION_YEAR_START")
    if fallback_edu_start is not None:
        fallback_edu_start = fallback_edu_start.strip() or None

    recency_step = max(0.0, _parse_float_env("PREDICTION_INTERNAL_RECENCY_STEP", 0.25))
    hw_comp_blend = max(0.0, min(0.5, _parse_float_env("PREDICTION_HOMEWORK_COMPLETION_BLEND", 0.0)))

    return NextExamPredictionConfig(
        calculation_version=os.getenv(
            "PREDICTION_CALCULATION_VERSION", PREDICTION_CALCULATION_VERSION
        ).strip()
        or PREDICTION_CALCULATION_VERSION,
        main_exam_weight=main_w,
        regular_internal_weight=internal_w,
        homework_weight=hw_w,
        main_term_keywords=_parse_keywords_env(
            "PREDICTION_MAIN_TERM_KEYWORDS", DEFAULT_PREDICTION_MAIN_TERM_KEYWORDS
        ),
        absent_mark_policy=absent_policy,
        internal_recency_step=recency_step,
        homework_max_points=hw_max,
        homework_min_reviewed_points=max(
            0.01, _parse_float_env("PREDICTION_HOMEWORK_MIN_REVIEWED_POINTS", 1.0)
        ),
        homework_completion_blend_weight=hw_comp_blend,
        trend_stable_threshold=max(0.0, _parse_float_env("PREDICTION_TREND_STABLE_THRESHOLD", 2.0)),
        progress_stable_threshold=max(
            0.0, _parse_float_env("PREDICTION_PROGRESS_STABLE_THRESHOLD", 2.0)
        ),
        fallback_education_year_start=fallback_edu_start,
        timezone=os.getenv("PREDICTION_SCHEDULER_TIMEZONE", "Asia/Kolkata").strip()
        or "Asia/Kolkata",
        scheduler_enabled=_parse_bool_env("PREDICTION_SCHEDULER_ENABLED", True),
        scheduler_hour=max(0, min(23, _parse_int_env("PREDICTION_SCHEDULER_HOUR", 1))),
        scheduler_minute=max(0, min(59, _parse_int_env("PREDICTION_SCHEDULER_MINUTE", 30))),
        scheduler_lock_timeout_seconds=max(
            1, _parse_int_env("PREDICTION_SCHEDULER_LOCK_TIMEOUT", 5)
        ),
    )
