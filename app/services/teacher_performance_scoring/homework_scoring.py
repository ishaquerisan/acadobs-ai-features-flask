"""Component B: Homework Management Scoring (15% base weight).

Evaluates teacher homework quality and follow-through (never raw record volume):
- Targeting (25%): fraction of active students in `homeworks.class_id` assigned via `homework_assignments`.
- Timeliness (25%): published before `due_date` (100), on `due_date` (75), after `due_date` (25), missing due_date (50).
- Review / Checking (35%): reviewing submitted online homework (`solved_file` non-empty -> `points > 0` or `remarks`)
  or grading/remarking offline homework.
- Alignment (15%): homework targets classes/subjects assigned to the teacher (`timetables`/`staffs`/`staff_subjects`).

Strict rules:
- NEVER treat `homework_assignments.is_seen` as homework completion or teacher review.
- Exclude deleted (`trash != 0`) homework records.
- Deduplicate identical homework duplicates in the same class/subject/date.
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
    safe_float,
    to_date,
)


@dataclass(frozen=True)
class TeacherHomeworkResult:
    available: bool
    score: Optional[float]
    homework_count: int = 0
    total_assignments: int = 0
    submitted_count: int = 0
    reviewed_count: int = 0
    targeting_score: Optional[float] = None
    timeliness_score: Optional[float] = None
    review_score: Optional[float] = None
    alignment_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_homework_score(
    hw_rows: Sequence[Mapping[str, Any]],
    assignments_by_hw: Mapping[int, Sequence[Mapping[str, Any]]],
    class_student_counts: Mapping[int, int],
    ctx: TeacherAssignmentContext,
    config: TeacherScoringConfig,
) -> TeacherHomeworkResult:
    """Pure deterministic computation of Component B for one teacher."""
    if not hw_rows:
        if config.homework_penalize_missing_records and ctx.assigned_class_ids:
            return TeacherHomeworkResult(
                available=True,
                score=0.0,
                deduction_reasons=["No homework records created for assigned classes in this period."],
                reason="missing_homework_records",
            )
        return TeacherHomeworkResult(
            available=False,
            score=None,
            reason="no_homework_records_in_period",
        )

    # Deduplicate duplicate homework posts (same class, subject, title, due_date)
    deduped_hws: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
    for row in hw_rows:
        key = (
            int(row["class_id"]) if row.get("class_id") is not None else 0,
            int(row["subject_id"]) if row.get("subject_id") is not None else 0,
            str(row.get("title") or "").strip().lower(),
            to_date(row.get("due_date")),
        )
        existing = deduped_hws.get(key)
        if existing is None or int(row["homework_id"]) >= int(existing["homework_id"]):
            deduped_hws[key] = row

    targeting_vals: List[float] = []
    timeliness_vals: List[float] = []
    review_vals: List[float] = []
    alignment_vals: List[float] = []

    total_assignments = 0
    submitted_count = 0
    reviewed_count = 0
    active_dates: Set[date] = set()
    unreviewed_submissions = 0
    late_publications = 0
    unaligned_count = 0

    has_assignment_ctx = bool(ctx.assigned_class_ids or ctx.assigned_subject_ids)

    for row in deduped_hws.values():
        hw_id = int(row["homework_id"])
        class_id = int(row["class_id"]) if row.get("class_id") is not None else None
        subject_id = int(row["subject_id"]) if row.get("subject_id") is not None else None
        due_date = to_date(row.get("due_date"))
        created_date = to_date(row.get("created_at"))
        hw_type = str(row.get("homework_type") or "").strip().lower()

        if created_date is not None:
            active_dates.add(created_date)

        # Deduplicate homework_assignments per student (never read is_seen!)
        per_student: Dict[int, Mapping[str, Any]] = {}
        for arow in assignments_by_hw.get(hw_id, ()):
            sid = arow.get("student_id")
            if sid is None:
                continue
            prev = per_student.get(int(sid))
            if prev is None or int(arow.get("assignment_id") or 0) >= int(prev.get("assignment_id") or 0):
                per_student[int(sid)] = arow

        assigned_rows = list(per_student.values())
        assigned_in_class = sum(
            1 for a in assigned_rows if class_id is None or int(a.get("student_class_id") or 0) == class_id
        )
        total_assignments += len(assigned_rows)

        # 1. Targeting
        expected_students = class_student_counts.get(class_id, 0) if class_id is not None else 0
        if expected_students > 0:
            targeting_vals.append(min((assigned_in_class / expected_students) * 100.0, 100.0))
        else:
            targeting_vals.append(100.0 if assigned_rows else 0.0)

        # 2. Timeliness
        if due_date is None:
            timeliness_vals.append(50.0)
            late_publications += 1
        elif created_date is not None:
            if created_date < due_date:
                timeliness_vals.append(100.0)
            elif created_date == due_date:
                timeliness_vals.append(75.0)
            else:
                timeliness_vals.append(25.0)
                late_publications += 1

        # 3. Review / Checking (strictly ignoring is_seen!)
        hw_submitted = 0
        hw_submitted_reviewed = 0
        hw_checked_any = 0
        for a in assigned_rows:
            solved_file = str(a.get("solved_file") or "").strip()
            points = safe_float(a.get("points"))
            remarks = str(a.get("remarks") or "").strip()
            is_reviewed = (points is not None and points > 0) or bool(remarks)
            if is_reviewed:
                hw_checked_any += 1
            if solved_file:
                hw_submitted += 1
                if is_reviewed:
                    hw_submitted_reviewed += 1

            # Record teacher checking date if updatedAt reflects checking
            upd_dt = to_date(a.get("updated_at"))
            if is_reviewed and upd_dt is not None:
                active_dates.add(upd_dt)

        submitted_count += hw_submitted
        if hw_submitted > 0:
            reviewed_count += hw_submitted_reviewed
            review_vals.append((hw_submitted_reviewed / hw_submitted) * 100.0)
            if hw_submitted_reviewed < hw_submitted:
                unreviewed_submissions += hw_submitted - hw_submitted_reviewed
        elif hw_type == "offline" and assigned_rows:
            # Offline homework checked in class (points/remarks recorded directly)
            if hw_checked_any > 0:
                reviewed_count += hw_checked_any
                review_vals.append(min((hw_checked_any / len(assigned_rows)) * 100.0, 100.0))

        # 4. Alignment with teacher's assigned classes & subjects
        if has_assignment_ctx and class_id is not None:
            if ctx.timetable_class_subjects and subject_id is not None:
                aligned = (class_id, subject_id) in ctx.timetable_class_subjects or (
                    class_id == ctx.homeroom_class_id
                    and (not ctx.assigned_subject_ids or subject_id in ctx.assigned_subject_ids)
                )
            else:
                aligned = class_id in ctx.assigned_class_ids
            alignment_vals.append(100.0 if aligned else 0.0)
            if not aligned:
                unaligned_count += 1

    targeting_score = round(sum(targeting_vals) / len(targeting_vals), 2) if targeting_vals else None
    timeliness_score = round(sum(timeliness_vals) / len(timeliness_vals), 2) if timeliness_vals else None
    review_score = round(sum(review_vals) / len(review_vals), 2) if review_vals else None
    alignment_score = round(sum(alignment_vals) / len(alignment_vals), 2) if alignment_vals else None

    combined, eff_weights = combine_weighted_submetrics(
        {
            "targeting": targeting_score,
            "timeliness": timeliness_score,
            "review": review_score,
            "alignment": alignment_score,
        },
        config.homework_metric_weights,
    )

    reasons: List[str] = []
    if unreviewed_submissions > 0:
        reasons.append(f"{unreviewed_submissions} submitted homework assignment(s) were not reviewed/graded.")
    if late_publications > 0:
        reasons.append(f"{late_publications} homework item(s) had missing or past-due publication dates.")
    if unaligned_count > 0:
        reasons.append(f"{unaligned_count} homework item(s) did not match assigned classes/subjects.")

    return TeacherHomeworkResult(
        available=combined is not None,
        score=combined,
        homework_count=len(deduped_hws),
        total_assignments=total_assignments,
        submitted_count=submitted_count,
        reviewed_count=reviewed_count,
        targeting_score=targeting_score,
        timeliness_score=timeliness_score,
        review_score=review_score,
        alignment_score=alignment_score,
        effective_metric_weights=eff_weights,
        active_dates=active_dates,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_homework_metrics",
    )


def fetch_and_calculate_teacher_homework_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> Dict[int, TeacherHomeworkResult]:
    """Bulk-fetch homeworks and homework_assignments for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    hw_rows = db.execute(
        text(
            """
            SELECT
                h.id AS homework_id,
                h.teacher_id,
                h.class_id,
                h.subject_id,
                h.title,
                h.due_date,
                h.type AS homework_type,
                h.createdAt AS created_at
            FROM homeworks h
            WHERE h.school_id = :school_id
              AND h.teacher_id IN :teacher_ids
              AND (h.trash IS NULL OR h.trash = 0)
              AND COALESCE(h.due_date, DATE(h.createdAt)) >= :period_start
              AND COALESCE(h.due_date, DATE(h.createdAt)) <= :period_end
            ORDER BY h.teacher_id ASC, h.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    hws_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    hw_ids: List[int] = []
    referenced_class_ids: Set[int] = set()
    for r in hw_rows:
        tid = int(r["teacher_id"])
        hws_by_teacher[tid].append(r)
        hw_ids.append(int(r["homework_id"]))
        if r["class_id"] is not None:
            referenced_class_ids.add(int(r["class_id"]))

    assignments_by_hw: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    if hw_ids:
        ha_rows = db.execute(
            text(
                """
                SELECT
                    ha.id AS assignment_id,
                    ha.homework_id,
                    ha.student_id,
                    ha.points,
                    ha.remarks,
                    ha.solved_file,
                    ha.updatedAt AS updated_at,
                    s.class_id AS student_class_id
                FROM homework_assignments ha
                INNER JOIN students s ON s.id = ha.student_id
                WHERE ha.homework_id IN :hw_ids
                  AND s.school_id = :school_id
                  AND s.status = 'active'
                  AND (s.alumni IS NULL OR s.alumni = 0)
                  AND (s.trash IS NULL OR s.trash = 0)
                ORDER BY ha.homework_id ASC, ha.id ASC
                """
            ).bindparams(bindparam("hw_ids", expanding=True)),
            {"hw_ids": sorted(set(hw_ids)), "school_id": school_id},
        ).mappings().all()
        for ar in ha_rows:
            assignments_by_hw[int(ar["homework_id"])].append(ar)

    class_student_counts = fetch_class_active_student_counts(db, school_id, referenced_class_ids)

    return {
        tid: calculate_teacher_homework_score(
            hw_rows=hws_by_teacher.get(tid, ()),
            assignments_by_hw=assignments_by_hw,
            class_student_counts=class_student_counts,
            ctx=ctx,
            config=config,
        )
        for tid, ctx in teacher_contexts.items()
    }
