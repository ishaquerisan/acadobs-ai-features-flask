"""Component D: Student Progress Monitoring Scoring (10% base weight).

Evaluates meaningful student progress monitoring from existing supported tables:
- `student_competency_assessments` (`recorded_by = teacher_id`)
- `student_co_scholastic_assessments` (`recorded_by = teacher_id`)

Sub-metrics:
- Student Coverage (40%): distinct assessed active students vs active students in those classes.
- Indicator / Area Completeness (35%): completeness of active indicators/areas per `(student_id, exam_id)`.
- Documentation Quality (25%): valid ratings/scores combined with meaningful teacher remarks.

Anti-manipulation rules:
- Deduplicates by `(student_id, exam_id, indicator_id)` and `(student_id, exam_id, area_id)`
  so repeated edits do not multiply credit.
- Excludes trashed exams (`exams.trash != 0`) and inactive/trashed students.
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
class TeacherStudentProgressResult:
    available: bool
    score: Optional[float]
    assessed_student_count: int = 0
    competency_record_count: int = 0
    co_scholastic_record_count: int = 0
    student_coverage_score: Optional[float] = None
    indicator_completeness_score: Optional[float] = None
    documentation_quality_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_student_progress_score(
    competency_rows: Sequence[Mapping[str, Any]],
    co_scholastic_rows: Sequence[Mapping[str, Any]],
    total_active_indicators: int,
    total_active_areas: int,
    class_student_counts: Mapping[int, int],
    ctx: TeacherAssignmentContext,
    config: TeacherScoringConfig,
) -> TeacherStudentProgressResult:
    """Pure deterministic computation of Component D for one teacher."""
    if not competency_rows and not co_scholastic_rows:
        return TeacherStudentProgressResult(
            available=False,
            score=None,
            reason="no_student_progress_records_in_period",
        )

    # Deduplicate competency assessments by (student_id, exam_id, indicator_id)
    dedup_comp: Dict[Tuple[int, int, int], Mapping[str, Any]] = {}
    for row in competency_rows:
        key = (int(row["student_id"]), int(row["exam_id"]), int(row["indicator_id"]))
        prev = dedup_comp.get(key)
        if prev is None or int(row["assessment_id"]) >= int(prev["assessment_id"]):
            dedup_comp[key] = row

    # Deduplicate co-scholastic assessments by (student_id, exam_id, area_id)
    dedup_cosch: Dict[Tuple[int, int, int], Mapping[str, Any]] = {}
    for row in co_scholastic_rows:
        key = (int(row["student_id"]), int(row["exam_id"]), int(row["area_id"]))
        prev = dedup_cosch.get(key)
        if prev is None or int(row["assessment_id"]) >= int(prev["assessment_id"]):
            dedup_cosch[key] = row

    assessed_students: Set[int] = set()
    referenced_classes: Set[int] = set()
    active_dates: Set[date] = set()
    doc_quality_vals: List[float] = []
    comp_per_student_exam: Dict[Tuple[int, int], Set[int]] = defaultdict(set)
    cosch_per_student_exam: Dict[Tuple[int, int], Set[int]] = defaultdict(set)
    missing_remarks_count = 0

    for (sid, eid, iid), row in dedup_comp.items():
        assessed_students.add(sid)
        if row.get("student_class_id") is not None:
            referenced_classes.add(int(row["student_class_id"]))
        dt = to_date(row.get("assessment_date"))
        if dt is not None:
            active_dates.add(dt)

        rating = str(row.get("rating") or "").strip()
        remarks = str(row.get("remarks") or "").strip()
        has_rating = bool(rating)
        has_remarks = len(remarks) >= 3
        if not has_remarks:
            missing_remarks_count += 1
        doc_quality_vals.append((50.0 if has_rating else 0.0) + (50.0 if has_remarks else 0.0))
        comp_per_student_exam[(sid, eid)].add(iid)

    for (sid, eid, aid), row in dedup_cosch.items():
        assessed_students.add(sid)
        if row.get("student_class_id") is not None:
            referenced_classes.add(int(row["student_class_id"]))
        dt = to_date(row.get("assessment_date"))
        if dt is not None:
            active_dates.add(dt)

        score_val = safe_float(row.get("score"))
        grade = str(row.get("grade") or "").strip()
        remarks = str(row.get("remarks") or "").strip()
        has_eval = (score_val is not None and 0.0 <= score_val <= 100.0) or bool(grade)
        has_remarks = len(remarks) >= 3
        if not has_remarks:
            missing_remarks_count += 1
        doc_quality_vals.append((50.0 if has_eval else 0.0) + (50.0 if has_remarks else 0.0))
        cosch_per_student_exam[(sid, eid)].add(aid)

    # 1. Student coverage across referenced classes (or homeroom class)
    target_classes = referenced_classes or ({ctx.homeroom_class_id} if ctx.homeroom_class_id else set())
    total_target_students = sum(class_student_counts.get(cid, 0) for cid in target_classes)
    if total_target_students > 0:
        student_coverage_score: Optional[float] = round(
            min((len(assessed_students) / total_target_students) * 100.0, 100.0), 2
        )
    else:
        student_coverage_score = 100.0 if assessed_students else None

    # 2. Indicator & area completeness
    completeness_vals: List[float] = []
    if total_active_indicators > 0 and comp_per_student_exam:
        for indicators_set in comp_per_student_exam.values():
            completeness_vals.append(
                min((len(indicators_set) / total_active_indicators) * 100.0, 100.0)
            )
    if total_active_areas > 0 and cosch_per_student_exam:
        for areas_set in cosch_per_student_exam.values():
            completeness_vals.append(
                min((len(areas_set) / total_active_areas) * 100.0, 100.0)
            )

    indicator_completeness_score = (
        round(sum(completeness_vals) / len(completeness_vals), 2)
        if completeness_vals
        else None
    )

    # 3. Documentation quality
    documentation_quality_score = (
        round(sum(doc_quality_vals) / len(doc_quality_vals), 2)
        if doc_quality_vals
        else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {
            "student_coverage": student_coverage_score,
            "indicator_completeness": indicator_completeness_score,
            "documentation_quality": documentation_quality_score,
        },
        config.progress_metric_weights,
    )

    reasons: List[str] = []
    if student_coverage_score is not None and student_coverage_score < 100.0:
        reasons.append(
            f"Assessed {len(assessed_students)} of {total_target_students} active student(s) in covered class(es)."
        )
    if indicator_completeness_score is not None and indicator_completeness_score < 100.0:
        reasons.append("Some student progress evaluations did not cover all active competency indicators/areas.")
    if missing_remarks_count > 0:
        reasons.append(f"{missing_remarks_count} progress assessment record(s) lacked qualitative remarks.")

    return TeacherStudentProgressResult(
        available=combined is not None,
        score=combined,
        assessed_student_count=len(assessed_students),
        competency_record_count=len(dedup_comp),
        co_scholastic_record_count=len(dedup_cosch),
        student_coverage_score=student_coverage_score,
        indicator_completeness_score=indicator_completeness_score,
        documentation_quality_score=documentation_quality_score,
        effective_metric_weights=eff_weights,
        active_dates=active_dates,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_progress_metrics",
    )


def fetch_and_calculate_teacher_progress_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> Dict[int, TeacherStudentProgressResult]:
    """Bulk-fetch competency and co-scholastic progress assessments recorded by school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    comp_rows = db.execute(
        text(
            """
            SELECT
                sca.id AS assessment_id,
                sca.recorded_by,
                sca.student_id,
                sca.exam_id,
                sca.indicator_id,
                sca.rating,
                sca.remarks,
                DATE(sca.createdAt) AS assessment_date,
                s.class_id AS student_class_id
            FROM student_competency_assessments sca
            INNER JOIN students s ON s.id = sca.student_id
            INNER JOIN exams e ON e.id = sca.exam_id
            INNER JOIN competency_indicators ci ON ci.id = sca.indicator_id
            WHERE sca.school_id = :school_id
              AND sca.recorded_by IN :teacher_ids
              AND s.school_id = :school_id
              AND s.status = 'active'
              AND (s.alumni IS NULL OR s.alumni = 0)
              AND (s.trash IS NULL OR s.trash = 0)
              AND e.school_id = :school_id
              AND (e.trash IS NULL OR e.trash = 0)
              AND ci.status = 1
              AND DATE(sca.createdAt) >= :period_start
              AND DATE(sca.createdAt) <= :period_end
            ORDER BY sca.recorded_by ASC, sca.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    cosch_rows = db.execute(
        text(
            """
            SELECT
                scsa.id AS assessment_id,
                scsa.recorded_by,
                scsa.student_id,
                scsa.exam_id,
                scsa.area_id,
                scsa.grade,
                scsa.score,
                scsa.remarks,
                COALESCE(scsa.assessed_at, DATE(scsa.createdAt)) AS assessment_date,
                s.class_id AS student_class_id
            FROM student_co_scholastic_assessments scsa
            INNER JOIN students s ON s.id = scsa.student_id
            INNER JOIN exams e ON e.id = scsa.exam_id
            INNER JOIN co_scholastic_areas ca ON ca.id = scsa.area_id
            WHERE scsa.school_id = :school_id
              AND scsa.recorded_by IN :teacher_ids
              AND s.school_id = :school_id
              AND s.status = 'active'
              AND (s.alumni IS NULL OR s.alumni = 0)
              AND (s.trash IS NULL OR s.trash = 0)
              AND e.school_id = :school_id
              AND (e.trash IS NULL OR e.trash = 0)
              AND ca.status = 1
              AND COALESCE(scsa.assessed_at, DATE(scsa.createdAt)) >= :period_start
              AND COALESCE(scsa.assessed_at, DATE(scsa.createdAt)) <= :period_end
            ORDER BY scsa.recorded_by ASC, scsa.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    # Active indicator & area counts for this school (or global school_id IS NULL)
    total_active_indicators = int(
        db.execute(
            text(
                """
                SELECT COUNT(*)
                FROM competency_indicators ci
                INNER JOIN competencies c ON c.id = ci.competency_id
                WHERE ci.status = 1
                  AND c.status = 1
                  AND (c.school_id IS NULL OR c.school_id = :school_id)
                """
            ),
            {"school_id": school_id},
        ).scalar()
        or 0
    )

    total_active_areas = int(
        db.execute(
            text(
                """
                SELECT COUNT(*)
                FROM co_scholastic_areas ca
                WHERE ca.status = 1
                  AND (ca.school_id IS NULL OR ca.school_id = :school_id)
                """
            ),
            {"school_id": school_id},
        ).scalar()
        or 0
    )

    comp_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    cosch_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    referenced_classes: Set[int] = set()

    for r in comp_rows:
        comp_by_teacher[int(r["recorded_by"])].append(r)
        if r["student_class_id"] is not None:
            referenced_classes.add(int(r["student_class_id"]))

    for r in cosch_rows:
        cosch_by_teacher[int(r["recorded_by"])].append(r)
        if r["student_class_id"] is not None:
            referenced_classes.add(int(r["student_class_id"]))

    for ctx in teacher_contexts.values():
        if ctx.homeroom_class_id is not None:
            referenced_classes.add(ctx.homeroom_class_id)

    class_student_counts = fetch_class_active_student_counts(db, school_id, referenced_classes)

    return {
        tid: calculate_teacher_student_progress_score(
            competency_rows=comp_by_teacher.get(tid, ()),
            co_scholastic_rows=cosch_by_teacher.get(tid, ()),
            total_active_indicators=total_active_indicators,
            total_active_areas=total_active_areas,
            class_student_counts=class_student_counts,
            ctx=ctx,
            config=config,
        )
        for tid, ctx in teacher_contexts.items()
    }
