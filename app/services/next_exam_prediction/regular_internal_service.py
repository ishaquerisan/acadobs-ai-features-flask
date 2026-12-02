"""Regular Internal Assessment Performance Service.

Evaluates post-exam regular internal assessments (`exam_id IS NULL`) recorded
strictly AFTER `baseline_exam_date` for the same school, student, class, and subject.

Features:
- Excludes deleted, invalid, missing `max_marks`, and duplicate entries
- Normalizes every assessment to percentage: `(marks_obtained / max_marks) * 100`
- Computes both simple average and configurable recency-weighted average
  (giving newer internal assessments greater influence than older ones)
- Computes latest/previous internal percentages, net change, and trend
  (`improving`, `stable`, `declining`, `insufficient_data`)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.config.next_exam_prediction_config import NextExamPredictionConfig
from app.services.next_exam_prediction.main_exam_service import (
    deduplicate_mark_rows,
    extract_valid_mark_values,
)
from app.services.next_exam_prediction.marks_repository import parse_date_safe


@dataclass(frozen=True)
class RegularInternalAssessmentItem:
    """Single normalized post-exam regular internal assessment."""

    internal_mark_id: int
    internal_name: str
    assessment_date: date
    marks_obtained: float
    max_marks: float
    normalized_percentage: float
    recency_weight: float = 1.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "internal_mark_id": self.internal_mark_id,
            "internal_name": self.internal_name,
            "assessment_date": self.assessment_date.isoformat(),
            "marks_obtained": round(self.marks_obtained, 2),
            "max_marks": round(self.max_marks, 2),
            "normalized_percentage": round(self.normalized_percentage, 2),
            "recency_weight": round(self.recency_weight, 4),
        }


@dataclass(frozen=True)
class RegularInternalPerformance:
    """Aggregated regular internal assessment metrics after the latest Main/Term exam."""

    available: bool
    count: int
    recency_weighted_average: Optional[float]
    simple_average: Optional[float]
    latest_percentage: Optional[float]
    previous_percentage: Optional[float]
    improvement_delta: Optional[float]
    trend: str  # 'improving' | 'stable' | 'declining' | 'insufficient_data'
    assessments: List[RegularInternalAssessmentItem] = field(default_factory=list)
    excluded_pre_exam_count: int = 0
    invalid_records_ignored: int = 0
    absent_excluded_count: int = 0


def _classify_trend(delta: Optional[float], stable_threshold: float) -> str:
    if delta is None:
        return "insufficient_data"
    if delta > stable_threshold:
        return "improving"
    if delta < -stable_threshold:
        return "declining"
    return "stable"


def calculate_regular_internal_performance(
    subject_mark_rows: Sequence[Mapping[str, Any]],
    baseline_exam_date: date,
    config: NextExamPredictionConfig,
    as_of_date: Optional[date] = None,
) -> RegularInternalPerformance:
    """
    Compute post-exam regular internal assessment average and trend for one student+subject.

    Only considers rows where:
    - `exam_id IS NULL`
    - `assessment_date > baseline_exam_date`
    - `assessment_date <= as_of_date` (when `as_of_date` is provided)
    """
    deduped = deduplicate_mark_rows(subject_mark_rows)
    raw_items: List[tuple[date, int, str, float, float, float]] = []
    excluded_pre_exam = 0
    invalid_ignored = 0
    absent_excluded = 0

    for row in deduped:
        if row.get("exam_id") is not None:
            continue

        assessment_date = parse_date_safe(row.get("assessment_date"))
        if assessment_date is None:
            invalid_ignored += 1
            continue

        if assessment_date <= baseline_exam_date:
            excluded_pre_exam += 1
            continue

        if as_of_date is not None and assessment_date > as_of_date:
            continue

        obtained, max_marks, status_code = extract_valid_mark_values(row, config)
        if status_code == "absent_excluded":
            absent_excluded += 1
            continue
        if status_code != "valid" or obtained is None or max_marks is None:
            invalid_ignored += 1
            continue

        pct = (obtained / max_marks) * 100.0
        name = str(row.get("internal_name") or "").strip() or f"Internal #{row['internal_id']}"
        raw_items.append(
            (assessment_date, int(row["internal_id"]), name, obtained, max_marks, pct)
        )

    if not raw_items:
        return RegularInternalPerformance(
            available=False,
            count=0,
            recency_weighted_average=None,
            simple_average=None,
            latest_percentage=None,
            previous_percentage=None,
            improvement_delta=None,
            trend="insufficient_data",
            assessments=[],
            excluded_pre_exam_count=excluded_pre_exam,
            invalid_records_ignored=invalid_ignored,
            absent_excluded_count=absent_excluded,
        )

    # Chronological order: oldest -> newest
    raw_items.sort(key=lambda item: (item[0], item[1]))

    # Configurable linear recency weighting: w_i = 1.0 + i * recency_step
    step = max(0.0, config.internal_recency_step)
    raw_weights = [1.0 + (idx * step) for idx in range(len(raw_items))]
    weight_sum = sum(raw_weights)
    norm_weights = [w / weight_sum for w in raw_weights]

    assessments: List[RegularInternalAssessmentItem] = []
    for (dt, iid, name, obtained, max_m, pct), w_norm in zip(raw_items, norm_weights):
        assessments.append(
            RegularInternalAssessmentItem(
                internal_mark_id=iid,
                internal_name=name,
                assessment_date=dt,
                marks_obtained=obtained,
                max_marks=max_m,
                normalized_percentage=pct,
                recency_weight=w_norm,
            )
        )

    pcts = [item.normalized_percentage for item in assessments]
    simple_avg = sum(pcts) / len(pcts)
    weighted_avg = sum(item.normalized_percentage * item.recency_weight for item in assessments)

    latest_pct = pcts[-1]
    previous_pct = pcts[-2] if len(pcts) >= 2 else None

    if len(pcts) < 2:
        improvement_delta = None
        trend = "insufficient_data"
    elif len(pcts) <= 3:
        improvement_delta = latest_pct - pcts[0]
        trend = _classify_trend(improvement_delta, config.trend_stable_threshold)
    else:
        mid = len(pcts) // 2
        earlier_avg = sum(pcts[:mid]) / mid
        recent_avg = sum(pcts[mid:]) / (len(pcts) - mid)
        improvement_delta = recent_avg - earlier_avg
        trend = _classify_trend(improvement_delta, config.trend_stable_threshold)

    return RegularInternalPerformance(
        available=True,
        count=len(assessments),
        recency_weighted_average=round(weighted_avg, 4),
        simple_average=round(simple_avg, 4),
        latest_percentage=round(latest_pct, 2),
        previous_percentage=round(previous_pct, 2) if previous_pct is not None else None,
        improvement_delta=round(improvement_delta, 2) if improvement_delta is not None else None,
        trend=trend,
        assessments=assessments,
        excluded_pre_exam_count=excluded_pre_exam,
        invalid_records_ignored=invalid_ignored,
        absent_excluded_count=absent_excluded,
    )
