"""Component F: Professional Attendance Scoring (10% base weight).

Evaluates the teacher's own attendance from `staff_attendance`, `leave_requests`, and
`schools.teacher_check_in_time`:
- Presence (75%):
  - `Present` -> 1.0 credit / 1.0 eligible day
  - `Late` -> `teacher_late_attendance_credit` (default 0.85) / 1.0 eligible day
  - `Half Day` -> if covered by approved half-day leave, 0.5 / 0.5 eligible day; else `teacher_half_day_credit` (0.50) / 1.0
  - `Leave` -> excluded from eligible working day denominator
  - `Absent` -> excluded if covered by approved full-day leave request; 0.5 unexcused if covered by half-day leave; else 0.0 / 1.0
  - Blank (`''`) or missing days -> NEVER treated as absence
- Punctuality (25%, when `schools.teacher_check_in_time` and `check_in_time` are present):
  - Check-in <= target + grace_minutes (default 10 min) -> 100
  - <= target + 30 min -> 70
  - > target + 30 min -> 40
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    combine_weighted_submetrics,
    to_date,
    to_time,
)


@dataclass(frozen=True)
class TeacherProfessionalAttendanceResult:
    available: bool
    score: Optional[float]
    eligible_days: float = 0.0
    present_count: int = 0
    late_count: int = 0
    half_day_count: int = 0
    absent_count: int = 0
    leave_excluded_count: int = 0
    approved_leave_excused_count: int = 0
    presence_score: Optional[float] = None
    punctuality_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def _matching_approved_leave_duration(
    att_date: Optional[date],
    approved_leaves: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    """Return 'full', 'half', or None if no approved leave covers `att_date`."""
    if att_date is None or not approved_leaves:
        return None
    matched: Optional[str] = None
    for lv in approved_leaves:
        f_dt = to_date(lv.get("from_date"))
        t_dt = to_date(lv.get("to_date"))
        if f_dt is None or t_dt is None:
            continue
        if f_dt <= att_date <= t_dt:
            dur = str(lv.get("leave_duration") or "full").strip().lower()
            if dur != "half":
                return "full"
            matched = "half"
    return matched


def _minutes_after_target(check_in: time, target: time) -> float:
    base = date(2000, 1, 1)
    dt_in = datetime.combine(base, check_in)
    dt_target = datetime.combine(base, target)
    return (dt_in - dt_target).total_seconds() / 60.0


def calculate_teacher_professional_attendance_score(
    attendance_rows: Sequence[Mapping[str, Any]],
    approved_leaves: Sequence[Mapping[str, Any]],
    school_check_in_time: Optional[time],
    config: TeacherScoringConfig,
) -> TeacherProfessionalAttendanceResult:
    """Pure deterministic computation of Component F for one teacher."""
    if not attendance_rows:
        return TeacherProfessionalAttendanceResult(
            available=False,
            score=None,
            reason="no_staff_attendance_records",
        )

    # Deduplicate by date (latest record wins)
    deduped: Dict[date, Mapping[str, Any]] = {}
    for row in attendance_rows:
        dt = to_date(row.get("date"))
        if dt is None:
            continue
        prev = deduped.get(dt)
        if prev is None or int(row.get("attendance_id") or 0) >= int(prev.get("attendance_id") or 0):
            deduped[dt] = row

    earned_credit = 0.0
    eligible_days = 0.0
    present_count = 0
    late_count = 0
    half_day_count = 0
    absent_count = 0
    leave_excluded_count = 0
    approved_leave_excused_count = 0
    punctuality_scores: List[float] = []

    for att_date, row in sorted(deduped.items()):
        status_str = str(row.get("status") or "").strip().lower()
        if not status_str:
            # Blank status is ignored, never counted as absent
            continue

        leave_dur = (
            _matching_approved_leave_duration(att_date, approved_leaves)
            if config.apply_approved_teacher_leave_requests
            else None
        )

        attended_day = False
        if status_str == "present":
            present_count += 1
            earned_credit += 1.0
            eligible_days += 1.0
            attended_day = True
        elif status_str == "late":
            late_count += 1
            earned_credit += config.teacher_late_attendance_credit
            eligible_days += 1.0
            attended_day = True
        elif status_str in ("half day", "half_day", "halfday"):
            half_day_count += 1
            attended_day = True
            if leave_dur == "full":
                leave_excluded_count += 1
                approved_leave_excused_count += 1
            elif leave_dur == "half":
                earned_credit += 0.5
                eligible_days += 0.5
                approved_leave_excused_count += 1
            else:
                earned_credit += config.teacher_half_day_credit
                eligible_days += 1.0
        elif status_str == "leave":
            leave_excluded_count += 1
        elif status_str == "absent":
            if leave_dur == "full":
                leave_excluded_count += 1
                approved_leave_excused_count += 1
            elif leave_dur == "half":
                absent_count += 1
                eligible_days += 0.5
                approved_leave_excused_count += 1
            else:
                absent_count += 1
                eligible_days += 1.0

        # Punctuality from actual check_in_time when school target check-in time is configured
        if attended_day and school_check_in_time is not None:
            ci_time = to_time(row.get("check_in_time"))
            if ci_time is not None:
                late_mins = _minutes_after_target(ci_time, school_check_in_time)
                if late_mins <= float(config.teacher_check_in_grace_minutes):
                    punctuality_scores.append(100.0)
                elif late_mins <= 30.0:
                    punctuality_scores.append(70.0)
                else:
                    punctuality_scores.append(40.0)

    if eligible_days <= 0:
        return TeacherProfessionalAttendanceResult(
            available=False,
            score=None,
            eligible_days=0.0,
            present_count=present_count,
            late_count=late_count,
            half_day_count=half_day_count,
            absent_count=absent_count,
            leave_excluded_count=leave_excluded_count,
            approved_leave_excused_count=approved_leave_excused_count,
            reason="no_eligible_staff_attendance_days",
        )

    presence_score = round(min((earned_credit / eligible_days) * 100.0, 100.0), 2)
    punctuality_score = (
        round(sum(punctuality_scores) / len(punctuality_scores), 2)
        if punctuality_scores
        else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {"presence": presence_score, "punctuality": punctuality_score},
        config.professional_attendance_weights,
    )

    reasons: List[str] = []
    if absent_count > 0:
        reasons.append(f"{absent_count} unexcused absence day(s) recorded.")
    if late_count > 0:
        reasons.append(f"{late_count} late arrival day(s) recorded.")
    if punctuality_score is not None and punctuality_score < 100.0:
        reasons.append("Check-in times exceeded the school's check-in grace window on some days.")

    return TeacherProfessionalAttendanceResult(
        available=combined is not None,
        score=combined,
        eligible_days=round(eligible_days, 2),
        present_count=present_count,
        late_count=late_count,
        half_day_count=half_day_count,
        absent_count=absent_count,
        leave_excluded_count=leave_excluded_count,
        approved_leave_excused_count=approved_leave_excused_count,
        presence_score=presence_score,
        punctuality_score=punctuality_score,
        effective_metric_weights=eff_weights,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_attendance_metrics",
    )


def fetch_and_calculate_teacher_professional_attendance_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    school_check_in_time: Optional[time],
    config: TeacherScoringConfig,
) -> Dict[int, TeacherProfessionalAttendanceResult]:
    """Bulk-fetch staff_attendance and approved teacher leave_requests for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    sa_rows = db.execute(
        text(
            """
            SELECT
                sa.id AS attendance_id,
                sa.staff_id,
                sa.date,
                sa.status,
                sa.check_in_time
            FROM staff_attendance sa
            WHERE sa.school_id = :school_id
              AND sa.staff_id IN :teacher_ids
              AND (sa.trash IS NULL OR sa.trash = 0)
              AND sa.date >= :period_start
              AND sa.date <= :period_end
            ORDER BY sa.staff_id ASC, sa.date ASC, sa.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    att_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    for r in sa_rows:
        att_by_teacher[int(r["staff_id"])].append(r)

    leaves_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    if config.apply_approved_teacher_leave_requests:
        lv_rows = db.execute(
            text(
                """
                SELECT
                    user_id,
                    from_date,
                    to_date,
                    leave_duration,
                    half_section
                FROM leave_requests
                WHERE school_id = :school_id
                  AND user_id IN :teacher_ids
                  AND role IN ('teacher', 'staff')
                  AND status = 'approved'
                  AND (trash IS NULL OR trash = 0)
                  AND from_date <= :period_end
                  AND to_date >= :period_start
                """
            ).bindparams(bindparam("teacher_ids", expanding=True)),
            {
                "school_id": school_id,
                "teacher_ids": teacher_ids,
                "period_start": period_start,
                "period_end": period_end,
            },
        ).mappings().all()
        for lv in lv_rows:
            leaves_by_teacher[int(lv["user_id"])].append(lv)

    return {
        tid: calculate_teacher_professional_attendance_score(
            attendance_rows=att_by_teacher.get(tid, ()),
            approved_leaves=leaves_by_teacher.get(tid, ()),
            school_check_in_time=school_check_in_time,
            config=config,
        )
        for tid in teacher_ids
    }
