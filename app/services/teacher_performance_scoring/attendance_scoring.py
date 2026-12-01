"""Component C: Attendance Management Scoring (5% base weight).

Evaluates the teacher's responsibility for marking student attendance accurately and on time
(NOT the students' attendance percentage):
- Completeness (45%): proportion of active students in the class marked in `attendance_marked`.
- Timeliness (35%): `DATE(attendance.createdAt)` vs `attendance.date` (same day 100, +1 day 75, later 50).
- Coverage (20%): days marked by the teacher vs active school attendance days on the teacher's
  assigned timetable/homeroom schedule (avoiding false credit when expected days are skipped).

Strict rules:
- Deduplicate duplicate attendance submissions for the same `(class_id, date, period, subject_id)`.
- Missing attendance records are NEVER treated as completed work.
- Exclude trashed (`trash != 0`) attendance records.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    combine_weighted_submetrics,
    fetch_class_active_student_counts,
    to_date,
)

_VALID_ATT_STATUSES = {"present", "absent", "late", "leave"}


@dataclass(frozen=True)
class TeacherAttendanceMgmtResult:
    available: bool
    score: Optional[float]
    session_count: int = 0
    expected_days: int = 0
    covered_days: int = 0
    completeness_score: Optional[float] = None
    timeliness_score: Optional[float] = None
    coverage_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_attendance_mgmt_score(
    session_rows: Sequence[Mapping[str, Any]],
    marked_by_att_id: Mapping[int, Sequence[Mapping[str, Any]]],
    class_student_counts: Mapping[int, int],
    school_active_att_dates: Set[date],
    class_covered_dates_by_any_teacher: Mapping[int, Set[date]],
    ctx: TeacherAssignmentContext,
    config: TeacherScoringConfig,
) -> TeacherAttendanceMgmtResult:
    """Pure deterministic computation of Component C for one teacher."""
    # Deduplicate teacher's sessions by (class_id, date, period, subject_id)
    deduped: Dict[Tuple[int, Optional[date], int, int], Mapping[str, Any]] = {}
    for row in session_rows:
        key = (
            int(row["class_id"]),
            to_date(row.get("session_date")),
            int(row.get("period") or 0),
            int(row["subject_id"]) if row.get("subject_id") is not None else 0,
        )
        existing = deduped.get(key)
        if existing is None or int(row["attendance_id"]) >= int(existing["attendance_id"]):
            deduped[key] = row

    # Determine expected active dates where this teacher had attendance responsibility
    expected_dates: Set[date] = set()
    if school_active_att_dates:
        if ctx.homeroom_class_id is not None:
            for d in school_active_att_dates:
                # Count school active days; if another teacher already marked homeroom on d and this teacher didn't,
                # don't double-penalize unless this teacher didn't mark at all
                if d in class_covered_dates_by_any_teacher.get(ctx.homeroom_class_id, set()):
                    # Only include dates where this teacher marked OR homeroom class had no coverage
                    pass
            expected_dates = set(school_active_att_dates)
        elif deduped and ctx.timetable_weekdays:
            expected_dates = {
                d for d in school_active_att_dates if d.isoweekday() in ctx.timetable_weekdays
            }

    if not deduped:
        # Only penalize a homeroom teacher if the school actively used attendance in the period
        # AND their homeroom class had zero attendance marked by anyone AND has active students.
        if (
            ctx.homeroom_class_id is not None
            and len(school_active_att_dates) >= 1
            and class_student_counts.get(ctx.homeroom_class_id, 0) > 0
            and not class_covered_dates_by_any_teacher.get(ctx.homeroom_class_id)
        ):
            return TeacherAttendanceMgmtResult(
                available=True,
                score=0.0,
                session_count=0,
                expected_days=len(school_active_att_dates),
                covered_days=0,
                completeness_score=0.0,
                timeliness_score=None,
                coverage_score=0.0,
                effective_metric_weights={"completeness": 0.692308, "coverage": 0.307692},
                deduction_reasons=[
                    f"No attendance sessions recorded for homeroom class across {len(school_active_att_dates)} active school day(s)."
                ],
                reason="missing_homeroom_attendance",
            )
        return TeacherAttendanceMgmtResult(
            available=False,
            score=None,
            reason="no_attendance_sessions_recorded",
        )

    completeness_vals: List[float] = []
    timeliness_vals: List[float] = []
    teacher_marked_dates: Set[date] = set()
    active_dates: Set[date] = set()
    incomplete_sessions = 0
    late_sessions = 0

    for row in deduped.values():
        att_id = int(row["attendance_id"])
        class_id = int(row["class_id"])
        sess_date = to_date(row.get("session_date"))
        created_date = to_date(row.get("created_at"))

        if sess_date is not None:
            teacher_marked_dates.add(sess_date)
        if created_date is not None:
            active_dates.add(created_date)
        elif sess_date is not None:
            active_dates.add(sess_date)

        # Deduplicate attendance_marked per student
        per_student: Dict[int, str] = {}
        for mrow in marked_by_att_id.get(att_id, ()):
            sid = mrow.get("student_id")
            st = str(mrow.get("status") or "").strip().lower()
            if sid is not None and st in _VALID_ATT_STATUSES:
                per_student[int(sid)] = st

        expected_students = class_student_counts.get(class_id, 0)
        if expected_students > 0:
            comp_pct = min((len(per_student) / expected_students) * 100.0, 100.0)
            if comp_pct < 100.0:
                incomplete_sessions += 1
        elif len(per_student) > 0:
            comp_pct = 100.0
        else:
            comp_pct = 0.0
            incomplete_sessions += 1
        completeness_vals.append(comp_pct)

        if created_date is not None and sess_date is not None:
            delay = (created_date - sess_date).days
            if delay <= 0:
                timeliness_vals.append(config.attendance_same_day_score)
            elif delay == 1:
                timeliness_vals.append(config.attendance_next_day_score)
                late_sessions += 1
            else:
                timeliness_vals.append(config.attendance_late_entry_score)
                late_sessions += 1

    # Coverage: compare teacher's marked dates vs expected active school dates
    all_expected = expected_dates | teacher_marked_dates
    expected_days_cnt = len(all_expected)
    covered_days_cnt = len(teacher_marked_dates)

    # If homeroom class was covered by another teacher on some days, adjust denominator fairly
    if ctx.homeroom_class_id is not None:
        other_covered = (
            class_covered_dates_by_any_teacher.get(ctx.homeroom_class_id, set()) - teacher_marked_dates
        )
        adjusted_expected = all_expected - other_covered
        expected_days_cnt = max(len(adjusted_expected), covered_days_cnt)

    coverage_score: Optional[float] = (
        round(min((covered_days_cnt / expected_days_cnt) * 100.0, 100.0), 2)
        if expected_days_cnt > 0
        else None
    )

    completeness_score = (
        round(sum(completeness_vals) / len(completeness_vals), 2) if completeness_vals else None
    )
    timeliness_score = (
        round(sum(timeliness_vals) / len(timeliness_vals), 2) if timeliness_vals else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {
            "completeness": completeness_score,
            "timeliness": timeliness_score,
            "coverage": coverage_score,
        },
        config.attendance_metric_weights,
    )

    reasons: List[str] = []
    if incomplete_sessions > 0:
        reasons.append(f"{incomplete_sessions} attendance session(s) did not cover all active students in class.")
    if late_sessions > 0:
        reasons.append(f"{late_sessions} attendance session(s) were entered after the session date.")
    if coverage_score is not None and coverage_score < 100.0:
        missed = max(0, expected_days_cnt - covered_days_cnt)
        if missed > 0:
            reasons.append(f"Attendance was not recorded on {missed} active school day(s).")

    return TeacherAttendanceMgmtResult(
        available=combined is not None,
        score=combined,
        session_count=len(deduped),
        expected_days=expected_days_cnt,
        covered_days=covered_days_cnt,
        completeness_score=completeness_score,
        timeliness_score=timeliness_score,
        coverage_score=coverage_score,
        effective_metric_weights=eff_weights,
        active_dates=active_dates,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_attendance_metrics",
    )


def fetch_and_calculate_teacher_attendance_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> Dict[int, TeacherAttendanceMgmtResult]:
    """Bulk-fetch attendance sessions and marked student rows for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    # 1. Fetch all non-trashed attendance sessions in the school for the period
    # (needed both for teacher attribution and school active attendance dates / class coverage)
    all_att_rows = db.execute(
        text(
            """
            SELECT
                a.id AS attendance_id,
                a.teacher_id,
                a.class_id,
                a.subject_id,
                a.period,
                a.date AS session_date,
                a.createdAt AS created_at
            FROM attendance a
            WHERE a.school_id = :school_id
              AND (a.trash IS NULL OR a.trash = 0)
              AND a.date >= :period_start
              AND a.date <= :period_end
            ORDER BY a.id ASC
            """
        ),
        {
            "school_id": school_id,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    school_active_dates: Set[date] = set()
    class_covered_dates: Dict[int, Set[date]] = defaultdict(set)
    sessions_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    teacher_att_ids: List[int] = []
    referenced_class_ids: Set[int] = set()

    for ctx in teacher_contexts.values():
        if ctx.homeroom_class_id is not None:
            referenced_class_ids.add(ctx.homeroom_class_id)

    teacher_id_set = set(teacher_ids)
    for row in all_att_rows:
        sdate = to_date(row.get("session_date"))
        cid = int(row["class_id"])
        if sdate is not None:
            school_active_dates.add(sdate)
            class_covered_dates[cid].add(sdate)
        tid = row.get("teacher_id")
        if tid is not None and int(tid) in teacher_id_set:
            sessions_by_teacher[int(tid)].append(row)
            teacher_att_ids.append(int(row["attendance_id"]))
            referenced_class_ids.add(cid)

    marked_by_att: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    if teacher_att_ids:
        am_rows = db.execute(
            text(
                """
                SELECT
                    am.id AS marked_id,
                    am.attendance_id,
                    am.student_id,
                    am.status
                FROM attendance_marked am
                INNER JOIN students s ON s.id = am.student_id
                WHERE am.attendance_id IN :att_ids
                  AND s.school_id = :school_id
                  AND s.status = 'active'
                  AND (s.alumni IS NULL OR s.alumni = 0)
                  AND (s.trash IS NULL OR s.trash = 0)
                ORDER BY am.attendance_id ASC, am.id ASC
                """
            ).bindparams(bindparam("att_ids", expanding=True)),
            {"att_ids": sorted(set(teacher_att_ids)), "school_id": school_id},
        ).mappings().all()
        for mr in am_rows:
            marked_by_att[int(mr["attendance_id"])].append(mr)

    class_student_counts = fetch_class_active_student_counts(db, school_id, referenced_class_ids)

    return {
        tid: calculate_teacher_attendance_mgmt_score(
            session_rows=sessions_by_teacher.get(tid, ()),
            marked_by_att_id=marked_by_att,
            class_student_counts=class_student_counts,
            school_active_att_dates=school_active_dates,
            class_covered_dates_by_any_teacher=class_covered_dates,
            ctx=ctx,
            config=config,
        )
        for tid, ctx in teacher_contexts.items()
    }
