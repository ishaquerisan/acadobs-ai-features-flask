"""Post-Exam Homework Performance Service.

Evaluates homework assigned strictly AFTER `baseline_exam_date` for the same
school, student, class, and subject.

Verified Acadobs schema & fairness rules:
- `homework_assignments.is_seen` ONLY indicates view state and is NEVER treated
  as evidence of homework completion.
- `homework_assignments.points` defaults to `0` on row creation; `0` or `NULL`
  means unmarked and is NEVER treated as a confirmed zero score.
- Teacher-reviewed points (`1..max_points`, default `1..5`) are normalized via:
  `Homework Score = (Earned Points / Maximum Points) * 100`.
- If no teacher-reviewed homework evaluation is available, marks the homework
  component as `available = False` (`homework_score = None`) instead of assigning
  an artificial zero.
- Calculates earlier-vs-recent homework performance trend (`improving`, `stable`,
  `declining`, `insufficient_data`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.config.next_exam_prediction_config import NextExamPredictionConfig
from app.services.next_exam_prediction.main_exam_service import safe_float
from app.services.next_exam_prediction.marks_repository import parse_date_safe


@dataclass(frozen=True)
class HomeworkEvaluationItem:
    """Single post-exam homework assignment record."""

    homework_id: int
    assignment_id: int
    title: Optional[str]
    effective_date: date
    due_date: Optional[date]
    homework_type: Optional[str]
    submitted: bool
    reviewed: bool
    points: Optional[float]
    max_points: Optional[float]
    normalized_percentage: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "homework_id": self.homework_id,
            "assignment_id": self.assignment_id,
            "title": self.title,
            "effective_date": self.effective_date.isoformat(),
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "homework_type": self.homework_type,
            "submitted": self.submitted,
            "reviewed": self.reviewed,
            "points": round(self.points, 2) if self.points is not None else None,
            "max_points": round(self.max_points, 2) if self.max_points is not None else None,
            "normalized_percentage": (
                round(self.normalized_percentage, 2)
                if self.normalized_percentage is not None
                else None
            ),
        }


@dataclass(frozen=True)
class HomeworkPerformanceResult:
    """Aggregated post-exam homework performance and trend for one student+subject."""

    available: bool
    eligible_count: int
    submitted_count: int
    reviewed_count: int
    unreviewed_count: int
    overdue_unsubmitted_count: int
    completion_rate: Optional[float]
    performance_average: Optional[float]
    homework_score: Optional[float]
    earlier_period_average: Optional[float]
    recent_period_average: Optional[float]
    trend_delta: Optional[float]
    trend: str  # 'improving' | 'stable' | 'declining' | 'insufficient_data'
    items: List[HomeworkEvaluationItem] = field(default_factory=list)
    excluded_pre_exam_count: int = 0
    reason: Optional[str] = None


def _is_submitted(row: Mapping[str, Any], reviewed: bool) -> bool:
    """
    Determine whether homework has reliable submission evidence.
    NEVER uses `is_seen`.
    """
    if reviewed:
        return True
    solved_file = str(row.get("solved_file") or "").strip()
    return bool(solved_file)


def _classify_trend(delta: Optional[float], stable_threshold: float) -> str:
    if delta is None:
        return "insufficient_data"
    if delta > stable_threshold:
        return "improving"
    if delta < -stable_threshold:
        return "declining"
    return "stable"


def calculate_homework_performance(
    homework_rows: Sequence[Mapping[str, Any]],
    baseline_exam_date: date,
    config: NextExamPredictionConfig,
    as_of_date: Optional[date] = None,
) -> HomeworkPerformanceResult:
    """
    Compute post-exam homework score and trend for a single student and subject.

    Deduplicates by `homework_id` (keeping latest `assignment_id`), excludes records
    on or before `baseline_exam_date` or after `as_of_date`, and strictly ignores `is_seen`.
    """
    if not homework_rows:
        return HomeworkPerformanceResult(
            available=False,
            eligible_count=0,
            submitted_count=0,
            reviewed_count=0,
            unreviewed_count=0,
            overdue_unsubmitted_count=0,
            completion_rate=None,
            performance_average=None,
            homework_score=None,
            earlier_period_average=None,
            recent_period_average=None,
            trend_delta=None,
            trend="insufficient_data",
            items=[],
            reason="no_post_exam_homework",
        )

    # Deduplicate by homework_id (keep latest assignment_id)
    deduped: Dict[int, Mapping[str, Any]] = {}
    for row in homework_rows:
        hw_id = row.get("homework_id")
        if hw_id is None:
            continue
        hid = int(hw_id)
        existing = deduped.get(hid)
        if existing is None or int(row.get("assignment_id") or 0) >= int(
            existing.get("assignment_id") or 0
        ):
            deduped[hid] = row

    max_points = config.homework_max_points
    min_reviewed = config.homework_min_reviewed_points

    items: List[HomeworkEvaluationItem] = []
    excluded_pre_exam = 0

    for row in deduped.values():
        due_dt = parse_date_safe(row.get("due_date"))
        created_dt = parse_date_safe(row.get("homework_created_at"))
        effective_dt = due_dt or created_dt
        if effective_dt is None:
            continue

        if effective_dt <= baseline_exam_date:
            excluded_pre_exam += 1
            continue

        if as_of_date is not None and effective_dt > as_of_date:
            continue

        pts = safe_float(row.get("points"))
        reviewed = (
            pts is not None
            and max_points is not None
            and max_points > 0
            and min_reviewed <= pts <= max_points
        )
        submitted = _is_submitted(row, reviewed)
        norm_pct = ((pts / max_points) * 100.0) if (reviewed and pts is not None and max_points) else None

        items.append(
            HomeworkEvaluationItem(
                homework_id=int(row["homework_id"]),
                assignment_id=int(row.get("assignment_id") or 0),
                title=str(row["title"]).strip() if row.get("title") else None,
                effective_date=effective_dt,
                due_date=due_dt,
                homework_type=str(row["homework_type"]).strip() if row.get("homework_type") else None,
                submitted=submitted,
                reviewed=reviewed,
                points=pts if reviewed else None,
                max_points=max_points if reviewed else None,
                normalized_percentage=norm_pct,
            )
        )

    if not items:
        return HomeworkPerformanceResult(
            available=False,
            eligible_count=0,
            submitted_count=0,
            reviewed_count=0,
            unreviewed_count=0,
            overdue_unsubmitted_count=0,
            completion_rate=None,
            performance_average=None,
            homework_score=None,
            earlier_period_average=None,
            recent_period_average=None,
            trend_delta=None,
            trend="insufficient_data",
            items=[],
            excluded_pre_exam_count=excluded_pre_exam,
            reason="no_post_exam_homework",
        )

    items.sort(key=lambda item: (item.effective_date, item.homework_id))

    eligible_count = len(items)
    submitted_count = sum(1 for i in items if i.submitted)
    reviewed_items = [i for i in items if i.reviewed and i.normalized_percentage is not None]
    reviewed_count = len(reviewed_items)
    unreviewed_count = eligible_count - reviewed_count
    overdue_unsubmitted_count = sum(
        1
        for i in items
        if (not i.submitted)
        and i.due_date is not None
        and as_of_date is not None
        and i.due_date < as_of_date
    )

    completion_rate = round((submitted_count / eligible_count) * 100.0, 2)

    if reviewed_count == 0:
        # Teacher-reviewed evaluation is unavailable; NEVER assign an artificial 0 score.
        return HomeworkPerformanceResult(
            available=False,
            eligible_count=eligible_count,
            submitted_count=submitted_count,
            reviewed_count=0,
            unreviewed_count=unreviewed_count,
            overdue_unsubmitted_count=overdue_unsubmitted_count,
            completion_rate=completion_rate,
            performance_average=None,
            homework_score=None,
            earlier_period_average=None,
            recent_period_average=None,
            trend_delta=None,
            trend="insufficient_data",
            items=items,
            excluded_pre_exam_count=excluded_pre_exam,
            reason="no_reviewed_homework_scores",
        )

    reviewed_pcts = [float(i.normalized_percentage) for i in reviewed_items]  # type: ignore[arg-type]
    performance_avg = sum(reviewed_pcts) / len(reviewed_pcts)

    blend_w = config.homework_completion_blend_weight
    if blend_w > 0.0:
        hw_score = ((1.0 - blend_w) * performance_avg) + (blend_w * completion_rate)
    else:
        hw_score = performance_avg

    if len(reviewed_pcts) >= 2:
        mid = len(reviewed_pcts) // 2
        earlier_avg = sum(reviewed_pcts[:mid]) / mid
        recent_avg = sum(reviewed_pcts[mid:]) / (len(reviewed_pcts) - mid)
        trend_delta = recent_avg - earlier_avg
        trend = _classify_trend(trend_delta, config.trend_stable_threshold)
    else:
        earlier_avg = None
        recent_avg = None
        trend_delta = None
        trend = "insufficient_data"

    return HomeworkPerformanceResult(
        available=True,
        eligible_count=eligible_count,
        submitted_count=submitted_count,
        reviewed_count=reviewed_count,
        unreviewed_count=unreviewed_count,
        overdue_unsubmitted_count=overdue_unsubmitted_count,
        completion_rate=completion_rate,
        performance_average=round(performance_avg, 4),
        homework_score=round(hw_score, 4),
        earlier_period_average=round(earlier_avg, 2) if earlier_avg is not None else None,
        recent_period_average=round(recent_avg, 2) if recent_avg is not None else None,
        trend_delta=round(trend_delta, 2) if trend_delta is not None else None,
        trend=trend,
        items=items,
        excluded_pre_exam_count=excluded_pre_exam,
    )
