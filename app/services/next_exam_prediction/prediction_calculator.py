"""Next Examination Mark Prediction Calculation Service.

Combines:
- Latest Main/Term examination baseline (default weight: 35%)
- Post-exam regular internal assessments (`exam_id IS NULL`, default weight: 50% — highest priority)
- Post-exam homework performance (default weight: 15%)

Formula (when all components are available):
    Predicted Percentage = (Baseline % * 0.35) + (Regular Internal Avg * 0.50) + (Homework % * 0.15)

Missing component handling:
- Missing Main/Term baseline -> returns `calculation_status = 'insufficient_data'`.
- Missing Homework -> normalizes remaining weights (`0.35 / 0.85` and `0.50 / 0.85`).
- Missing Regular Internals -> marks `confidence_level = 'low'`, normalizes Main Exam
  (70%) and Homework (30%) so homework alone never dominates the prediction.
- Trend values explain and validate progress without adding arbitrary double-counted bonuses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from app.config.next_exam_prediction_config import NextExamPredictionConfig
from app.services.next_exam_prediction.homework_performance_service import (
    HomeworkPerformanceResult,
)
from app.services.next_exam_prediction.main_exam_service import (
    BaselineMainExam,
    MainExamSelectionResult,
)
from app.services.next_exam_prediction.regular_internal_service import (
    RegularInternalPerformance,
)


@dataclass(frozen=True)
class SubjectNextExamPredictionResult:
    """Complete explainable next-exam prediction for one student and one subject."""

    subject_id: int
    subject_name: Optional[str]
    calculation_status: str  # 'completed' | 'insufficient_data'
    calculation_version: str

    baseline: Optional[BaselineMainExam]
    regular_internal: RegularInternalPerformance
    homework: HomeworkPerformanceResult

    predicted_percentage: Optional[float]
    predicted_marks: Optional[float]
    predicted_max_marks: Optional[float]
    expected_change: Optional[float]
    progress_status: str  # 'improving' | 'stable' | 'declining' | 'insufficient_data'
    confidence_level: str  # 'high' | 'medium' | 'low'

    effective_weights: Dict[str, float] = field(default_factory=dict)
    explanation: str = ""
    calculation_details: Dict[str, Any] = field(default_factory=dict)


def _determine_confidence(
    baseline_available: bool,
    internal_count: int,
    homework_available: bool,
) -> str:
    if not baseline_available or internal_count == 0:
        return "low"
    if internal_count >= 2 and (homework_available or internal_count >= 3):
        return "high"
    return "medium"


def _determine_progress_status(
    expected_change: Optional[float],
    has_post_exam_evidence: bool,
    stable_threshold: float,
) -> str:
    if expected_change is None or not has_post_exam_evidence:
        return "insufficient_data"
    if expected_change > stable_threshold:
        return "improving"
    if expected_change < -stable_threshold:
        return "declining"
    return "stable"


def _build_explanation(
    baseline: Optional[BaselineMainExam],
    regular_internal: RegularInternalPerformance,
    homework: HomeworkPerformanceResult,
    predicted_pct: Optional[float],
    expected_change: Optional[float],
    progress_status: str,
    confidence_level: str,
) -> str:
    if baseline is None or predicted_pct is None:
        return (
            "Insufficient data: no valid Main/Term examination baseline was found for this subject."
        )

    parts = [
        f"Based on the latest Main/Term exam ({baseline.internal_name}: "
        f"{baseline.marks_obtained:g}/{baseline.max_marks:g}, {baseline.normalized_percentage:.1f}%)"
    ]

    if regular_internal.available and regular_internal.recency_weighted_average is not None:
        trend_note = (
            f", trend: {regular_internal.trend}"
            if regular_internal.trend != "insufficient_data"
            else ""
        )
        parts.append(
            f"{regular_internal.count} post-exam regular internal assessment(s) averaging "
            f"{regular_internal.recency_weighted_average:.1f}%{trend_note}"
        )
    else:
        parts.append("no post-exam regular internal assessments recorded yet (low confidence)")

    if homework.available and homework.homework_score is not None:
        hw_trend_note = (
            f", trend: {homework.trend}" if homework.trend != "insufficient_data" else ""
        )
        parts.append(
            f"reviewed homework performance of {homework.homework_score:.1f}% "
            f"({homework.reviewed_count}/{homework.eligible_count} reviewed{hw_trend_note})"
        )
    else:
        parts.append("no reviewed post-exam homework scores available (weights renormalized)")

    delta_str = ""
    if expected_change is not None:
        sign = "+" if expected_change >= 0 else ""
        delta_str = f" ({sign}{expected_change:.1f} percentage points vs. baseline)"

    summary = (
        f"{'; '.join(parts)}. Estimated next exam performance is {predicted_pct:.1f}%{delta_str} "
        f"— overall status: {progress_status}, confidence: {confidence_level}."
    )
    return summary


def calculate_subject_next_exam_prediction(
    subject_id: int,
    subject_name: Optional[str],
    main_exam_selection: MainExamSelectionResult,
    regular_internal: RegularInternalPerformance,
    homework: HomeworkPerformanceResult,
    config: NextExamPredictionConfig,
    target_max_marks: Optional[float] = None,
) -> SubjectNextExamPredictionResult:
    """
    Pure deterministic next-exam prediction calculation for one student and subject.
    """
    baseline = main_exam_selection.latest_main_exam

    if baseline is None:
        explanation = _build_explanation(
            baseline=None,
            regular_internal=regular_internal,
            homework=homework,
            predicted_pct=None,
            expected_change=None,
            progress_status="insufficient_data",
            confidence_level="low",
        )
        details = {
            "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
            "reason": "no_valid_main_term_baseline",
            "configured_weights": config.component_weights,
            "effective_weights": {},
            "baseline": None,
            "main_exam_diagnostics": {
                "invalid_records_ignored": main_exam_selection.invalid_records_ignored,
                "absent_excluded_count": main_exam_selection.absent_excluded_count,
                "non_main_exam_linked_count": main_exam_selection.non_main_exam_linked_count,
            },
            "regular_internal": {
                "available": False,
                "count": 0,
                "assessments": [],
            },
            "homework": {
                "available": False,
                "eligible_count": 0,
                "items": [],
            },
            "explanation": explanation,
        }
        return SubjectNextExamPredictionResult(
            subject_id=subject_id,
            subject_name=subject_name,
            calculation_status="insufficient_data",
            calculation_version=config.calculation_version,
            baseline=None,
            regular_internal=regular_internal,
            homework=homework,
            predicted_percentage=None,
            predicted_marks=None,
            predicted_max_marks=round(target_max_marks, 2)
            if (target_max_marks is not None and target_max_marks > 0)
            else None,
            expected_change=None,
            progress_status="insufficient_data",
            confidence_level="low",
            effective_weights={},
            explanation=explanation,
            calculation_details=details,
        )

    # Determine available components and renormalize weights
    available_scores: Dict[str, float] = {
        "main_exam": baseline.normalized_percentage,
    }
    if regular_internal.available and regular_internal.recency_weighted_average is not None:
        available_scores["regular_internal"] = regular_internal.recency_weighted_average
    if homework.available and homework.homework_score is not None:
        available_scores["homework"] = homework.homework_score

    base_weights = config.component_weights
    total_available_weight = sum(base_weights[k] for k in available_scores)
    effective_weights: Dict[str, float] = {
        k: base_weights[k] / total_available_weight for k in available_scores
    }

    # Weighted sum (no arbitrary bonus — avoids double-counting trend)
    raw_predicted_pct = sum(
        available_scores[k] * effective_weights[k] for k in available_scores
    )
    predicted_pct = max(0.0, min(100.0, raw_predicted_pct))

    resolved_max_marks = (
        float(target_max_marks)
        if (target_max_marks is not None and target_max_marks > 0)
        else baseline.max_marks
    )
    predicted_marks = (predicted_pct * resolved_max_marks) / 100.0
    expected_change = predicted_pct - baseline.normalized_percentage

    has_post_exam_evidence = regular_internal.available or homework.available
    confidence_level = _determine_confidence(
        baseline_available=True,
        internal_count=regular_internal.count,
        homework_available=homework.available,
    )
    progress_status = _determine_progress_status(
        expected_change=expected_change,
        has_post_exam_evidence=has_post_exam_evidence,
        stable_threshold=config.progress_stable_threshold,
    )

    explanation = _build_explanation(
        baseline=baseline,
        regular_internal=regular_internal,
        homework=homework,
        predicted_pct=predicted_pct,
        expected_change=expected_change,
        progress_status=progress_status,
        confidence_level=confidence_level,
    )

    contributions = {
        k: round(available_scores[k] * effective_weights[k], 4) for k in available_scores
    }

    details = {
        "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
        "formula": "Predicted % = sum(component_percentage * effective_weight)",
        "configured_weights": config.component_weights,
        "effective_weights": {k: round(v, 6) for k, v in effective_weights.items()},
        "component_contributions": contributions,
        "recency_weighting": {
            "internal_recency_step": config.internal_recency_step,
            "formula": "w_i = 1.0 + i * internal_recency_step (oldest to newest, normalized)",
        },
        "baseline": baseline.to_dict(),
        "main_exam_diagnostics": {
            "total_main_exams_found": len(main_exam_selection.all_main_exams),
            "invalid_records_ignored": main_exam_selection.invalid_records_ignored,
            "absent_excluded_count": main_exam_selection.absent_excluded_count,
            "non_main_exam_linked_count": main_exam_selection.non_main_exam_linked_count,
        },
        "regular_internal": {
            "available": regular_internal.available,
            "count": regular_internal.count,
            "simple_average": (
                round(regular_internal.simple_average, 2)
                if regular_internal.simple_average is not None
                else None
            ),
            "recency_weighted_average": (
                round(regular_internal.recency_weighted_average, 2)
                if regular_internal.recency_weighted_average is not None
                else None
            ),
            "latest_percentage": regular_internal.latest_percentage,
            "previous_percentage": regular_internal.previous_percentage,
            "improvement_delta": regular_internal.improvement_delta,
            "trend": regular_internal.trend,
            "excluded_pre_exam_count": regular_internal.excluded_pre_exam_count,
            "invalid_records_ignored": regular_internal.invalid_records_ignored,
            "absent_excluded_count": regular_internal.absent_excluded_count,
            "assessments": [item.to_dict() for item in regular_internal.assessments],
        },
        "homework": {
            "available": homework.available,
            "eligible_count": homework.eligible_count,
            "submitted_count": homework.submitted_count,
            "reviewed_count": homework.reviewed_count,
            "unreviewed_count": homework.unreviewed_count,
            "overdue_unsubmitted_count": homework.overdue_unsubmitted_count,
            "completion_rate": homework.completion_rate,
            "performance_average": (
                round(homework.performance_average, 2)
                if homework.performance_average is not None
                else None
            ),
            "homework_score": (
                round(homework.homework_score, 2)
                if homework.homework_score is not None
                else None
            ),
            "earlier_period_average": homework.earlier_period_average,
            "recent_period_average": homework.recent_period_average,
            "trend_delta": homework.trend_delta,
            "trend": homework.trend,
            "excluded_pre_exam_count": homework.excluded_pre_exam_count,
            "reason": homework.reason,
            "items": [item.to_dict() for item in homework.items],
        },
        "explanation": explanation,
    }

    return SubjectNextExamPredictionResult(
        subject_id=subject_id,
        subject_name=subject_name or baseline.subject_name,
        calculation_status="completed",
        calculation_version=config.calculation_version,
        baseline=baseline,
        regular_internal=regular_internal,
        homework=homework,
        predicted_percentage=round(predicted_pct, 2),
        predicted_marks=round(predicted_marks, 2),
        predicted_max_marks=round(resolved_max_marks, 2),
        expected_change=round(expected_change, 2),
        progress_status=progress_status,
        confidence_level=confidence_level,
        effective_weights={k: round(v, 6) for k, v in effective_weights.items()},
        explanation=explanation,
        calculation_details=details,
    )
