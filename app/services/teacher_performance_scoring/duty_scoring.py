"""Component G: Assigned Duty Completion Scoring (10% base weight).

Authoritative attribution & policy:
- Uses `duty_assignments.staff_id` (= `users.id`) to identify the responsible teacher.
- NEVER uses `duties.recorded_by` (which is the duty creator/administrator).
- Excludes deleted duties (`duties.trash != 0`) and deleted assignments (`duty_assignments.trash != 0`).
- Scoring policy:
  - Completed on or before deadline -> 100 (`duty_on_time_score`)
  - Completed after deadline -> 70 (`duty_late_score`)
  - Pending or in_progress before deadline -> Exclude until deadline (not penalized)
  - Pending or in_progress after deadline -> 0 (`duty_overdue_score`)
- Completion timestamp:
  - Uses `duty_assignments.completed_at`.
  - For historical records where `completed_at IS NULL`, falls back to `duty_assignments.updatedAt`
    and explicitly flags `fallback_timing_count` in audit metadata.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    to_date,
)


@dataclass(frozen=True)
class TeacherDutyResult:
    available: bool
    score: Optional[float]
    eligible_count: int = 0
    completed_count: int = 0
    on_time_count: int = 0
    late_count: int = 0
    pending_excluded_count: int = 0
    overdue_count: int = 0
    fallback_timing_count: int = 0
    duty_items: List[Dict[str, Any]] = field(default_factory=list)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_duty_score(
    assignment_rows: Sequence[Mapping[str, Any]],
    period_start: date,
    period_end: date,
    reference_date: date,
    config: TeacherScoringConfig,
) -> TeacherDutyResult:
    """Pure deterministic computation of Component G for one teacher."""
    if not assignment_rows:
        return TeacherDutyResult(
            available=False,
            score=None,
            reason="no_assigned_duties",
        )

    # Deduplicate by duty_id per teacher
    deduped: Dict[int, Mapping[str, Any]] = {}
    for row in assignment_rows:
        duty_id = row.get("duty_id")
        if duty_id is None:
            continue
        prev = deduped.get(int(duty_id))
        if prev is None or int(row.get("assignment_id") or 0) >= int(prev.get("assignment_id") or 0):
            deduped[int(duty_id)] = row

    scores: List[float] = []
    completed_count = 0
    on_time_count = 0
    late_count = 0
    pending_excluded_count = 0
    overdue_count = 0
    fallback_timing_count = 0
    duty_items: List[Dict[str, Any]] = []
    active_dates: Set[date] = set()

    for row in deduped.values():
        duty_id = int(row["duty_id"])
        status_str = str(row.get("status") or "pending").strip().lower()
        deadline = to_date(row.get("deadline"))
        completed_at_dt = to_date(row.get("completed_at"))
        updated_at_dt = to_date(row.get("updated_at"))
        title = str(row.get("title") or "")

        if status_str == "completed":
            used_fallback = False
            completion_date = completed_at_dt
            if completion_date is None:
                completion_date = updated_at_dt
                if completion_date is not None:
                    used_fallback = True

            # Determine whether this completed duty belongs to this reporting month:
            # 1) deadline falls inside [period_start, period_end], OR
            # 2) completed inside [period_start, period_end] (e.g. early completion or no deadline)
            in_period_by_deadline = (
                deadline is not None and period_start <= deadline <= period_end
            )
            in_period_by_completion = (
                completion_date is not None and period_start <= completion_date <= period_end
            )
            if not (in_period_by_deadline or in_period_by_completion):
                continue

            if used_fallback:
                fallback_timing_count += 1
            if completion_date is not None and period_start <= completion_date <= period_end:
                active_dates.add(completion_date)

            if deadline is None or completion_date is None or completion_date <= deadline:
                item_score = config.duty_on_time_score
                on_time_count += 1
                outcome = "completed_on_time"
            else:
                item_score = config.duty_late_score
                late_count += 1
                outcome = "completed_late"

            completed_count += 1
            scores.append(item_score)
            duty_items.append(
                {
                    "duty_id": duty_id,
                    "title": title,
                    "status": status_str,
                    "deadline": deadline.isoformat() if deadline else None,
                    "completed_date": completion_date.isoformat() if completion_date else None,
                    "timing_fallback_used": used_fallback,
                    "outcome": outcome,
                    "score": item_score,
                }
            )
        else:
            # Pending or in_progress
            if deadline is None:
                # No deadline -> cannot mark overdue; exclude until due
                pending_excluded_count += 1
                continue

            if not (period_start <= deadline <= period_end):
                continue

            # Exclude if deadline has not passed yet relative to reference_date
            if deadline >= reference_date:
                pending_excluded_count += 1
                duty_items.append(
                    {
                        "duty_id": duty_id,
                        "title": title,
                        "status": status_str,
                        "deadline": deadline.isoformat(),
                        "outcome": "pending_before_deadline_excluded",
                        "score": None,
                    }
                )
                continue

            # Deadline has strictly passed -> overdue (0)
            overdue_count += 1
            scores.append(config.duty_overdue_score)
            duty_items.append(
                {
                    "duty_id": duty_id,
                    "title": title,
                    "status": status_str,
                    "deadline": deadline.isoformat(),
                    "outcome": "overdue",
                    "score": config.duty_overdue_score,
                }
            )

    eligible_count = len(scores)
    if eligible_count == 0:
        return TeacherDutyResult(
            available=False,
            score=None,
            eligible_count=0,
            completed_count=0,
            on_time_count=0,
            late_count=0,
            pending_excluded_count=pending_excluded_count,
            overdue_count=0,
            fallback_timing_count=0,
            duty_items=duty_items,
            reason="no_eligible_duties_in_period",
        )

    avg_score = round(sum(scores) / eligible_count, 4)

    reasons: List[str] = []
    if overdue_count > 0:
        reasons.append(f"{overdue_count} assigned duty(ies) remained incomplete past their deadline.")
    if late_count > 0:
        reasons.append(f"{late_count} assigned duty(ies) were completed after the deadline.")
    if fallback_timing_count > 0:
        reasons.append(
            f"{fallback_timing_count} historical completed duty(ies) lacked `completed_at` and used `updatedAt` fallback."
        )

    return TeacherDutyResult(
        available=True,
        score=avg_score,
        eligible_count=eligible_count,
        completed_count=completed_count,
        on_time_count=on_time_count,
        late_count=late_count,
        pending_excluded_count=pending_excluded_count,
        overdue_count=overdue_count,
        fallback_timing_count=fallback_timing_count,
        duty_items=duty_items,
        active_dates=active_dates,
        deduction_reasons=reasons,
    )


def fetch_and_calculate_teacher_duty_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
    reference_date: Optional[date] = None,
) -> Dict[int, TeacherDutyResult]:
    """Bulk-fetch non-trashed duties & duty_assignments for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    if reference_date is None:
        from datetime import datetime
        reference_date = datetime.now(ZoneInfo(config.scheduler_timezone)).date()

    rows = db.execute(
        text(
            """
            SELECT
                da.id AS assignment_id,
                da.staff_id,
                da.duty_id,
                da.status,
                da.completed_at,
                da.updatedAt AS updated_at,
                d.title,
                d.start_date,
                d.deadline
            FROM duty_assignments da
            INNER JOIN duties d ON d.id = da.duty_id
            WHERE d.school_id = :school_id
              AND da.staff_id IN :teacher_ids
              AND (d.trash IS NULL OR d.trash = 0)
              AND (da.trash IS NULL OR da.trash = 0)
            ORDER BY da.staff_id ASC, da.duty_id ASC, da.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {"school_id": school_id, "teacher_ids": teacher_ids},
    ).mappings().all()

    rows_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        rows_by_teacher[int(r["staff_id"])].append(r)

    return {
        tid: calculate_teacher_duty_score(
            assignment_rows=rows_by_teacher.get(tid, ()),
            period_start=period_start,
            period_end=period_end,
            reference_date=reference_date,
            config=config,
        )
        for tid in teacher_ids
    }
