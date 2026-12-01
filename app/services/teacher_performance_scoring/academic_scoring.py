"""Component A: Academic and Assessment Responsibilities Scoring (25% base weight).

Evaluates teachers on actual recorded `internal_marks`, `marks`, and scheduled `exam_timetables`:
- Completeness (40%): fraction of active students in the target class with valid mark rows.
- Accuracy (20%): valid `max_marks > 0`, valid status (`present`/`absent`), and `0 <= marks_obtained <= max_marks`.
- Timeliness (20%): `DATE(internal_marks.createdAt)` vs assessment/exam date within configurable grace windows.
- Exam Fulfillment (20%): completion of scheduled `exam_timetables` matching the teacher's assigned
  classes/standards and subjects (`timetables` / `staffs` + `staff_subjects`).

Anti-manipulation & fairness rules:
- Deduplicates identical assessments and duplicate `marks` rows.
- Excludes deleted (`trash != 0`) `internal_marks` and deleted `exams`.
- Never invents teacher attribution for records where `recorded_by IS NULL`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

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
class TeacherAcademicResult:
    available: bool
    score: Optional[float]
    assessment_count: int = 0
    total_mark_rows: int = 0
    valid_mark_rows: int = 0
    completeness_score: Optional[float] = None
    accuracy_score: Optional[float] = None
    timeliness_score: Optional[float] = None
    exam_fulfillment_score: Optional[float] = None
    expected_exam_count: int = 0
    fulfilled_exam_count: int = 0
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_academic_score(
    internal_rows: Sequence[Mapping[str, Any]],
    mark_rows_by_internal: Mapping[int, Sequence[Mapping[str, Any]]],
    class_student_counts: Mapping[int, int],
    expected_exam_obligations: Sequence[Tuple[int, int, int]],  # (exam_id, class_id, subject_id)
    config: TeacherScoringConfig,
) -> TeacherAcademicResult:
    """Pure deterministic computation of Component A for one teacher."""
    if not internal_rows and not expected_exam_obligations:
        return TeacherAcademicResult(
            available=False,
            score=None,
            reason="no_academic_assessments_in_period",
        )

    # Deduplicate internal_marks by logical assessment key so repeated entries don't inflate credit
    deduped_internals: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
    for row in internal_rows:
        key = (
            int(row["class_id"]) if row.get("class_id") is not None else 0,
            int(row["subject_id"]) if row.get("subject_id") is not None else 0,
            int(row["exam_id"]) if row.get("exam_id") is not None else 0,
            str(row.get("internal_name") or "").strip().lower(),
            to_date(row.get("assessment_date")),
        )
        existing = deduped_internals.get(key)
        if existing is None or int(row["internal_id"]) >= int(existing["internal_id"]):
            deduped_internals[key] = row

    completeness_values: List[float] = []
    timeliness_values: List[float] = []
    total_mark_rows = 0
    valid_mark_rows = 0
    active_dates: Set[date] = set()
    fulfilled_pairs: Set[Tuple[int, int, int]] = set()
    incomplete_assessments = 0
    invalid_marks_found = 0
    late_entries = 0

    for row in deduped_internals.values():
        internal_id = int(row["internal_id"])
        class_id = int(row["class_id"]) if row.get("class_id") is not None else None
        subject_id = int(row["subject_id"]) if row.get("subject_id") is not None else None
        exam_id = int(row["exam_id"]) if row.get("exam_id") is not None else None
        max_marks = safe_float(row.get("max_marks"))
        assessment_date = to_date(row.get("assessment_date"))
        created_date = to_date(row.get("created_at"))

        if created_date is not None:
            active_dates.add(created_date)
        elif assessment_date is not None:
            active_dates.add(assessment_date)

        # Deduplicate marks per student for this internal_id
        student_marks: Dict[int, Mapping[str, Any]] = {}
        for mrow in mark_rows_by_internal.get(internal_id, ()):
            sid = mrow.get("student_id")
            if sid is None:
                continue
            prev = student_marks.get(int(sid))
            if prev is None or int(mrow.get("mark_id") or 0) >= int(prev.get("mark_id") or 0):
                student_marks[int(sid)] = mrow

        valid_students_in_assessment = 0
        for mrow in student_marks.values():
            total_mark_rows += 1
            status_str = str(mrow.get("status") or "").strip().lower()
            obtained = safe_float(mrow.get("marks_obtained"))

            is_valid = False
            if max_marks is not None and max_marks > 0:
                if status_str == "absent":
                    is_valid = True
                elif status_str == "present" and obtained is not None and 0.0 <= obtained <= max_marks:
                    is_valid = True

            if is_valid:
                valid_mark_rows += 1
                valid_students_in_assessment += 1
            else:
                invalid_marks_found += 1

        expected_students = class_student_counts.get(class_id, 0) if class_id is not None else 0
        if expected_students > 0:
            comp_pct = min((valid_students_in_assessment / expected_students) * 100.0, 100.0)
            if comp_pct < 100.0:
                incomplete_assessments += 1
        elif valid_students_in_assessment > 0:
            comp_pct = 100.0
        else:
            comp_pct = 0.0
            incomplete_assessments += 1
        completeness_values.append(comp_pct)

        if valid_students_in_assessment > 0 and exam_id is not None and class_id is not None and subject_id is not None:
            fulfilled_pairs.add((exam_id, class_id, subject_id))

        # Timeliness compared against exam_date (when available) or assessment_date
        ref_date = to_date(row.get("exam_date")) or assessment_date
        if created_date is not None and ref_date is not None:
            delay_days = (created_date - ref_date).days
            if delay_days <= config.academic_timely_grace_days:
                timeliness_values.append(100.0)
            elif delay_days <= config.academic_moderate_grace_days:
                timeliness_values.append(75.0)
                late_entries += 1
            else:
                timeliness_values.append(50.0)
                late_entries += 1

    # Exam fulfillment
    unique_expected = sorted(set(expected_exam_obligations))
    expected_exam_count = len(unique_expected)
    fulfilled_exam_count = sum(1 for item in unique_expected if item in fulfilled_pairs)

    if not deduped_internals and expected_exam_count > 0:
        # Teacher had scheduled exams for assigned classes/subjects but entered zero marks
        return TeacherAcademicResult(
            available=True,
            score=0.0,
            assessment_count=0,
            total_mark_rows=0,
            valid_mark_rows=0,
            completeness_score=0.0,
            accuracy_score=None,
            timeliness_score=None,
            exam_fulfillment_score=0.0,
            expected_exam_count=expected_exam_count,
            fulfilled_exam_count=0,
            effective_metric_weights={"exam_fulfillment": 1.0},
            deduction_reasons=[
                f"{expected_exam_count} scheduled exam assessment(s) for assigned classes/subjects have no recorded marks."
            ],
            reason="missing_expected_exam_marks",
        )

    completeness_score = (
        round(sum(completeness_values) / len(completeness_values), 2)
        if completeness_values
        else None
    )
    accuracy_score = (
        round((valid_mark_rows / total_mark_rows) * 100.0, 2)
        if total_mark_rows > 0
        else (0.0 if deduped_internals else None)
    )
    timeliness_score = (
        round(sum(timeliness_values) / len(timeliness_values), 2)
        if timeliness_values
        else None
    )
    exam_fulfillment_score = (
        round((fulfilled_exam_count / expected_exam_count) * 100.0, 2)
        if expected_exam_count > 0
        else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {
            "completeness": completeness_score,
            "accuracy": accuracy_score,
            "timeliness": timeliness_score,
            "exam_fulfillment": exam_fulfillment_score,
        },
        config.academic_metric_weights,
    )

    reasons: List[str] = []
    if incomplete_assessments > 0:
        reasons.append(f"{incomplete_assessments} assessment(s) had incomplete student mark coverage.")
    if invalid_marks_found > 0:
        reasons.append(f"{invalid_marks_found} mark entry(ies) had invalid scores or max_marks.")
    if late_entries > 0:
        reasons.append(f"{late_entries} assessment(s) were recorded after the {config.academic_timely_grace_days}-day grace window.")
    if expected_exam_count > 0 and fulfilled_exam_count < expected_exam_count:
        missing_cnt = expected_exam_count - fulfilled_exam_count
        reasons.append(f"{missing_cnt} scheduled exam assessment(s) had no marks submitted.")

    return TeacherAcademicResult(
        available=combined is not None,
        score=combined,
        assessment_count=len(deduped_internals),
        total_mark_rows=total_mark_rows,
        valid_mark_rows=valid_mark_rows,
        completeness_score=completeness_score,
        accuracy_score=accuracy_score,
        timeliness_score=timeliness_score,
        exam_fulfillment_score=exam_fulfillment_score,
        expected_exam_count=expected_exam_count,
        fulfilled_exam_count=fulfilled_exam_count,
        effective_metric_weights=eff_weights,
        active_dates=active_dates,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_academic_metrics",
    )


def fetch_and_calculate_teacher_academic_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> Dict[int, TeacherAcademicResult]:
    """Bulk-fetch internal_marks, marks, and exam_timetables for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    # 1. Fetch non-trashed internal_marks recorded by these teachers in period
    im_rows = db.execute(
        text(
            """
            SELECT
                im.id AS internal_id,
                im.school_id,
                im.class_id,
                im.subject_id,
                im.internal_name,
                im.max_marks,
                im.date AS assessment_date,
                im.recorded_by,
                im.exam_id,
                im.createdAt AS created_at,
                et.exam_date AS exam_date
            FROM internal_marks im
            LEFT JOIN exams e
                ON e.id = im.exam_id
            LEFT JOIN classes c
                ON c.id = im.class_id
            LEFT JOIN exam_timetables et
                ON et.exam_id = im.exam_id
               AND et.subject_id = im.subject_id
               AND et.standard = c.year
               AND et.school_id = im.school_id
               AND (et.trash IS NULL OR et.trash = 0)
            WHERE im.school_id = :school_id
              AND im.recorded_by IN :teacher_ids
              AND (im.trash IS NULL OR im.trash = 0)
              AND im.date >= :period_start
              AND im.date <= :period_end
              AND (
                  im.exam_id IS NULL
                  OR (e.id IS NOT NULL AND e.school_id = :school_id AND (e.trash IS NULL OR e.trash = 0))
              )
            ORDER BY im.recorded_by ASC, im.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    internals_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    internal_ids: List[int] = []
    referenced_class_ids: Set[int] = set()
    for r in im_rows:
        tid = int(r["recorded_by"])
        internals_by_teacher[tid].append(r)
        internal_ids.append(int(r["internal_id"]))
        if r["class_id"] is not None:
            referenced_class_ids.add(int(r["class_id"]))

    # 2. Fetch marks for those internal_marks
    marks_by_internal: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    if internal_ids:
        m_rows = db.execute(
            text(
                """
                SELECT
                    m.id AS mark_id,
                    m.internal_id,
                    m.student_id,
                    m.marks_obtained,
                    m.status
                FROM marks m
                INNER JOIN students s ON s.id = m.student_id
                WHERE m.internal_id IN :internal_ids
                  AND s.school_id = :school_id
                  AND (s.trash IS NULL OR s.trash = 0)
                ORDER BY m.internal_id ASC, m.id ASC
                """
            ).bindparams(bindparam("internal_ids", expanding=True)),
            {"internal_ids": sorted(set(internal_ids)), "school_id": school_id},
        ).mappings().all()
        for mr in m_rows:
            marks_by_internal[int(mr["internal_id"])].append(mr)

    # 3. Fetch active scheduled exam_timetables in period whose date has passed (<= period_end)
    exam_tt_rows = db.execute(
        text(
            """
            SELECT
                et.exam_id,
                et.subject_id,
                et.standard,
                et.exam_date
            FROM exam_timetables et
            INNER JOIN exams e ON e.id = et.exam_id
            WHERE et.school_id = :school_id
              AND (et.trash IS NULL OR et.trash = 0)
              AND (e.trash IS NULL OR e.trash = 0)
              AND COALESCE(et.status, 'scheduled') <> 'cancelled'
              AND et.exam_date >= :period_start
              AND et.exam_date <= :period_end
            """
        ),
        {
            "school_id": school_id,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    class_student_counts = fetch_class_active_student_counts(db, school_id, referenced_class_ids)

    # Build expected (exam_id, class_id, subject_id) per teacher using assigned classes/subjects
    results: Dict[int, TeacherAcademicResult] = {}
    for tid, ctx in teacher_contexts.items():
        expected_obligations: List[Tuple[int, int, int]] = []
        if exam_tt_rows and ctx.assigned_class_ids:
            for et in exam_tt_rows:
                std = int(et["standard"])
                subj = int(et["subject_id"])
                ex_id = int(et["exam_id"])
                if ctx.timetable_class_subjects:
                    for cid, tt_subj in ctx.timetable_class_subjects:
                        if tt_subj == subj and ctx.class_years.get(cid) == std:
                            expected_obligations.append((ex_id, cid, subj))
                elif ctx.homeroom_class_id is not None and ctx.class_years.get(ctx.homeroom_class_id) == std:
                    if not ctx.assigned_subject_ids or subj in ctx.assigned_subject_ids:
                        expected_obligations.append((ex_id, ctx.homeroom_class_id, subj))

        results[tid] = calculate_teacher_academic_score(
            internal_rows=internals_by_teacher.get(tid, ()),
            mark_rows_by_internal=marks_by_internal,
            class_student_counts=class_student_counts,
            expected_exam_obligations=expected_obligations,
            config=config,
        )

    return results
