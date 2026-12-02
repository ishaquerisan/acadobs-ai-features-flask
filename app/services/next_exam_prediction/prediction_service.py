"""On-Demand (Stateless) Orchestration Service for Student Subject-Wise Next Exam Predictions.

Calculates predictions dynamically on each GET request from live Acadobs tables
(`marks`, `internal_marks`, `exams`, `homeworks`, `homework_assignments`) without
persisting prediction rows in the database.

Supports:
- All subject predictions for a single student
- Detailed prediction & breakdown for a single student and subject
- Fast bulk class-wise prediction overview scoped to a required `subject_id` (no N+1)
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config.next_exam_prediction_config import (
    NextExamPredictionConfig,
    load_next_exam_prediction_config,
)
from app.services.next_exam_prediction.homework_performance_service import (
    HomeworkPerformanceResult,
    calculate_homework_performance,
)
from app.services.next_exam_prediction.main_exam_service import identify_latest_main_exam
from app.services.next_exam_prediction.marks_repository import (
    fetch_active_students_in_class,
    fetch_class_subject_homeworks_bulk,
    fetch_class_subject_marks_bulk,
    fetch_student_context,
    fetch_student_marks_rows,
    fetch_student_post_exam_homeworks,
    fetch_subject_names,
    resolve_student_academic_year,
)
from app.services.next_exam_prediction.prediction_calculator import (
    SubjectNextExamPredictionResult,
    calculate_subject_next_exam_prediction,
)
from app.services.next_exam_prediction.regular_internal_service import (
    RegularInternalPerformance,
    calculate_regular_internal_performance,
)


class StudentNotFoundError(LookupError):
    """Raised when a student does not exist or is trashed."""


class ClassNotFoundError(LookupError):
    """Raised when a class does not exist or is trashed."""


def _today_in_tz(tz_name: str) -> date:
    try:
        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:
        return datetime.now(timezone.utc).date()


def _serialize_result(
    *,
    result: SubjectNextExamPredictionResult,
    school_id: int,
    student_id: int,
    class_id: Optional[int],
    academic_year: str,
    calculated_at: datetime,
    include_details: bool = False,
) -> Dict[str, Any]:
    baseline = result.baseline
    item: Dict[str, Any] = {
        "school_id": school_id,
        "student_id": student_id,
        "class_id": class_id,
        "subject_id": result.subject_id,
        "subject_name": result.subject_name or f"Subject #{result.subject_id}",
        "academic_year": academic_year,
        "label": "Estimated Next Exam Marks",
        "baseline_exam": (
            {
                "exam_id": baseline.exam_id,
                "internal_mark_id": baseline.internal_mark_id,
                "exam_name": baseline.internal_name,
                "exam_date": baseline.exam_date.isoformat(),
                "marks_obtained": round(baseline.marks_obtained, 2),
                "max_marks": round(baseline.max_marks, 2),
                "normalized_percentage": round(baseline.normalized_percentage, 2),
            }
            if baseline is not None
            else None
        ),
        "regular_internal": {
            "count": result.regular_internal.count,
            "average_percentage": (
                round(result.regular_internal.recency_weighted_average, 2)
                if result.regular_internal.recency_weighted_average is not None
                else None
            ),
            "latest_percentage": result.regular_internal.latest_percentage,
            "previous_percentage": result.regular_internal.previous_percentage,
            "trend": result.regular_internal.trend,
        },
        "homework": {
            "count": result.homework.eligible_count,
            "score_percentage": (
                round(result.homework.homework_score, 2)
                if result.homework.homework_score is not None
                else None
            ),
            "trend": result.homework.trend,
        },
        "predicted_percentage": result.predicted_percentage,
        "predicted_marks": result.predicted_marks,
        "predicted_max_marks": result.predicted_max_marks,
        "expected_change": result.expected_change,
        "progress_status": result.progress_status,
        "confidence_level": result.confidence_level,
        "calculation_status": result.calculation_status,
        "calculation_version": result.calculation_version,
        "explanation": result.explanation,
        "calculated_at": calculated_at.isoformat(),
    }
    if include_details:
        item["calculation_details"] = result.calculation_details
    return item


def _compute_for_student_subject(
    *,
    subject_id: int,
    subject_name: Optional[str],
    subject_marks: List[Dict[str, Any]],
    homework_rows: Optional[List[Dict[str, Any]]],
    db: Optional[Session],
    school_id: int,
    student_id: int,
    class_id: Optional[int],
    cutoff_date: date,
    cfg: NextExamPredictionConfig,
    target_max_marks: Optional[float] = None,
) -> SubjectNextExamPredictionResult:
    main_selection = identify_latest_main_exam(
        subject_mark_rows=subject_marks,
        config=cfg,
        as_of_date=cutoff_date,
    )

    if main_selection.latest_main_exam is not None:
        baseline_date = main_selection.latest_main_exam.exam_date
        internal_perf = calculate_regular_internal_performance(
            subject_mark_rows=subject_marks,
            baseline_exam_date=baseline_date,
            config=cfg,
            as_of_date=cutoff_date,
        )
        if homework_rows is None and db is not None:
            hw_rows = fetch_student_post_exam_homeworks(
                db=db,
                school_id=school_id,
                student_id=student_id,
                subject_id=subject_id,
                after_date=baseline_date,
                as_of_date=cutoff_date,
                class_id=class_id,
            )
        else:
            hw_rows = homework_rows or []

        hw_perf = calculate_homework_performance(
            homework_rows=hw_rows,
            baseline_exam_date=baseline_date,
            config=cfg,
            as_of_date=cutoff_date,
        )
    else:
        internal_perf = RegularInternalPerformance(
            available=False,
            count=0,
            recency_weighted_average=None,
            simple_average=None,
            latest_percentage=None,
            previous_percentage=None,
            improvement_delta=None,
            trend="insufficient_data",
        )
        hw_perf = HomeworkPerformanceResult(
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
            reason="no_baseline_exam",
        )

    return calculate_subject_next_exam_prediction(
        subject_id=subject_id,
        subject_name=subject_name,
        main_exam_selection=main_selection,
        regular_internal=internal_perf,
        homework=hw_perf,
        config=cfg,
        target_max_marks=target_max_marks,
    )


def get_student_all_subject_predictions(
    db: Session,
    student_id: int,
    *,
    school_id: Optional[int] = None,
    academic_year: Optional[str] = None,
    target_max_marks: Optional[float] = None,
    as_of_date: Optional[date] = None,
    config: Optional[NextExamPredictionConfig] = None,
) -> Dict[str, Any]:
    """Calculate and return all subject-wise next exam predictions for a student on demand."""
    cfg = config or load_next_exam_prediction_config()
    ctx = fetch_student_context(db, student_id=student_id, school_id=school_id)
    if ctx is None:
        raise StudentNotFoundError(f"Student {student_id} not found")

    verified_school_id = int(ctx["school_id"])
    student_class_id = int(ctx["class_id"]) if ctx["class_id"] is not None else None
    cutoff_date = as_of_date or _today_in_tz(cfg.timezone)

    resolved_year, year_start = resolve_student_academic_year(
        db=db,
        school_id=verified_school_id,
        education_year_start=ctx.get("education_year_start"),
        as_of_date=cutoff_date,
        fallback_education_year_start=cfg.fallback_education_year_start,
    )
    target_year = academic_year.strip() if (academic_year and academic_year.strip()) else resolved_year

    mark_rows = fetch_student_marks_rows(
        db=db,
        school_id=verified_school_id,
        student_id=student_id,
        as_of_date=cutoff_date,
        class_id=student_class_id,
        academic_year=target_year,
        academic_year_start=year_start if academic_year is None else None,
    )

    rows_by_subject: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    subject_names: Dict[int, str] = {}
    for row in mark_rows:
        sid = row.get("subject_id")
        if sid is None:
            continue
        sid_int = int(sid)
        rows_by_subject[sid_int].append(row)
        if row.get("subject_name"):
            subject_names[sid_int] = str(row["subject_name"]).strip()

    missing_name_ids = [sid for sid in rows_by_subject if sid not in subject_names]
    if missing_name_ids:
        subject_names.update(fetch_subject_names(db, missing_name_ids))

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    items: List[Dict[str, Any]] = []

    for sid in sorted(rows_by_subject.keys()):
        result = _compute_for_student_subject(
            subject_id=sid,
            subject_name=subject_names.get(sid),
            subject_marks=rows_by_subject[sid],
            homework_rows=None,
            db=db,
            school_id=verified_school_id,
            student_id=student_id,
            class_id=student_class_id,
            cutoff_date=cutoff_date,
            cfg=cfg,
            target_max_marks=target_max_marks,
        )
        items.append(
            _serialize_result(
                result=result,
                school_id=verified_school_id,
                student_id=student_id,
                class_id=student_class_id,
                academic_year=target_year,
                calculated_at=now_utc,
                include_details=False,
            )
        )

    return {
        "success": True,
        "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
        "student": {
            "id": int(ctx["id"]),
            "full_name": ctx["full_name"],
            "reg_no": ctx["reg_no"],
            "roll_number": ctx["roll_number"],
            "school_id": verified_school_id,
            "school_name": ctx["school_name"],
            "class_id": student_class_id,
            "classname": ctx["classname"],
            "division": ctx["class_division"],
        },
        "academic_year": target_year,
        "as_of_date": cutoff_date.isoformat(),
        "total_subjects": len(items),
        "predictions": items,
    }


def get_student_subject_prediction_detail(
    db: Session,
    student_id: int,
    subject_id: int,
    *,
    school_id: Optional[int] = None,
    academic_year: Optional[str] = None,
    target_max_marks: Optional[float] = None,
    as_of_date: Optional[date] = None,
    config: Optional[NextExamPredictionConfig] = None,
) -> Dict[str, Any]:
    """Calculate and return complete prediction breakdown and assessment/homework history for one subject."""
    cfg = config or load_next_exam_prediction_config()
    ctx = fetch_student_context(db, student_id=student_id, school_id=school_id)
    if ctx is None:
        raise StudentNotFoundError(f"Student {student_id} not found")

    verified_school_id = int(ctx["school_id"])
    student_class_id = int(ctx["class_id"]) if ctx["class_id"] is not None else None
    cutoff_date = as_of_date or _today_in_tz(cfg.timezone)

    resolved_year, year_start = resolve_student_academic_year(
        db=db,
        school_id=verified_school_id,
        education_year_start=ctx.get("education_year_start"),
        as_of_date=cutoff_date,
        fallback_education_year_start=cfg.fallback_education_year_start,
    )
    target_year = academic_year.strip() if (academic_year and academic_year.strip()) else resolved_year

    mark_rows = fetch_student_marks_rows(
        db=db,
        school_id=verified_school_id,
        student_id=student_id,
        as_of_date=cutoff_date,
        class_id=student_class_id,
        subject_id=subject_id,
        academic_year=target_year,
        academic_year_start=year_start if academic_year is None else None,
    )

    subject_names = fetch_subject_names(db, [subject_id])
    subj_name = subject_names.get(subject_id)
    if not subj_name and mark_rows and mark_rows[0].get("subject_name"):
        subj_name = str(mark_rows[0]["subject_name"]).strip()

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    result = _compute_for_student_subject(
        subject_id=subject_id,
        subject_name=subj_name,
        subject_marks=mark_rows,
        homework_rows=None,
        db=db,
        school_id=verified_school_id,
        student_id=student_id,
        class_id=student_class_id,
        cutoff_date=cutoff_date,
        cfg=cfg,
        target_max_marks=target_max_marks,
    )

    return {
        "success": True,
        "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
        "student": {
            "id": int(ctx["id"]),
            "full_name": ctx["full_name"],
            "reg_no": ctx["reg_no"],
            "roll_number": ctx["roll_number"],
            "school_id": verified_school_id,
            "school_name": ctx["school_name"],
            "class_id": student_class_id,
            "classname": ctx["classname"],
            "division": ctx["class_division"],
        },
        "academic_year": target_year,
        "as_of_date": cutoff_date.isoformat(),
        "prediction": _serialize_result(
            result=result,
            school_id=verified_school_id,
            student_id=student_id,
            class_id=student_class_id,
            academic_year=target_year,
            calculated_at=now_utc,
            include_details=True,
        ),
    }


def get_class_next_exam_predictions(
    db: Session,
    class_id: int,
    school_id: int,
    subject_id: int,
    *,
    academic_year: Optional[str] = None,
    progress_status: Optional[str] = None,
    confidence_level: Optional[str] = None,
    search: Optional[str] = None,
    target_max_marks: Optional[float] = None,
    as_of_date: Optional[date] = None,
    page: int = 1,
    page_size: int = 20,
    config: Optional[NextExamPredictionConfig] = None,
) -> Dict[str, Any]:
    """
    Calculate and return paginated class-wise predictions for a single `subject_id` on demand.

    Uses bulk SQL queries (2 queries total for all class students, zero N+1) so real-time
    computation stays fast even for large classes.
    """
    cfg = config or load_next_exam_prediction_config()
    class_row = db.execute(
        text(
            """
            SELECT c.id, c.school_id, c.classname, c.year, c.division, sc.education_year_start
            FROM classes c
            INNER JOIN schools sc ON sc.id = c.school_id
            WHERE c.id = :class_id
              AND c.school_id = :school_id
              AND (c.trash IS NULL OR c.trash = 0)
              AND (sc.trash IS NULL OR sc.trash = 0)
            LIMIT 1
            """
        ),
        {"class_id": int(class_id), "school_id": int(school_id)},
    ).mappings().first()

    if not class_row:
        raise ClassNotFoundError(f"Class {class_id} not found in school {school_id}")

    cutoff_date = as_of_date or _today_in_tz(cfg.timezone)
    resolved_year, year_start = resolve_student_academic_year(
        db=db,
        school_id=school_id,
        education_year_start=class_row.get("education_year_start"),
        as_of_date=cutoff_date,
        fallback_education_year_start=cfg.fallback_education_year_start,
    )
    target_year = academic_year.strip() if (academic_year and academic_year.strip()) else resolved_year

    students = fetch_active_students_in_class(
        db=db,
        school_id=school_id,
        class_id=class_id,
        search=search,
    )
    subject_names = fetch_subject_names(db, [subject_id])
    subj_name = subject_names.get(subject_id) or f"Subject #{subject_id}"

    if not students:
        return {
            "success": True,
            "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
            "school_id": int(school_id),
            "subject": {"id": int(subject_id), "subject_name": subj_name},
            "academic_year": target_year,
            "as_of_date": cutoff_date.isoformat(),
            "class_details": {
                "id": int(class_row["id"]),
                "classname": class_row["classname"],
                "year": class_row["year"],
                "division": class_row["division"],
            },
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_records": 0,
                "total_pages": 0,
                "has_next": False,
                "has_previous": page > 1,
            },
            "items": [],
        }

    student_ids = [int(s["id"]) for s in students]

    # Bulk Query 1: All marks for all matched students in this class + subject
    all_mark_rows = fetch_class_subject_marks_bulk(
        db=db,
        school_id=school_id,
        class_id=class_id,
        subject_id=subject_id,
        student_ids=student_ids,
        as_of_date=cutoff_date,
        academic_year=target_year,
        academic_year_start=year_start if academic_year is None else None,
    )
    marks_by_student: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for row in all_mark_rows:
        marks_by_student[int(row["student_id"])].append(row)

    # Identify earliest baseline date across the class to bulk-fetch homework in 1 query
    main_selections = {
        sid: identify_latest_main_exam(marks_by_student.get(sid, ()), cfg, as_of_date=cutoff_date)
        for sid in student_ids
    }
    baseline_dates = [
        sel.latest_main_exam.exam_date
        for sel in main_selections.values()
        if sel.latest_main_exam is not None
    ]

    hw_by_student: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    if baseline_dates:
        earliest_baseline = min(baseline_dates)
        # Bulk Query 2: All post-exam homeworks for this class + subject
        all_hw_rows = fetch_class_subject_homeworks_bulk(
            db=db,
            school_id=school_id,
            class_id=class_id,
            subject_id=subject_id,
            student_ids=student_ids,
            after_date=earliest_baseline,
            as_of_date=cutoff_date,
        )
        for row in all_hw_rows:
            hw_by_student[int(row["student_id"])].append(row)

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    computed_items: List[Dict[str, Any]] = []

    for stu in students:
        sid = int(stu["id"])
        sel = main_selections[sid]
        if sel.latest_main_exam is not None:
            b_date = sel.latest_main_exam.exam_date
            internal_perf = calculate_regular_internal_performance(
                subject_mark_rows=marks_by_student.get(sid, ()),
                baseline_exam_date=b_date,
                config=cfg,
                as_of_date=cutoff_date,
            )
            hw_perf = calculate_homework_performance(
                homework_rows=hw_by_student.get(sid, ()),
                baseline_exam_date=b_date,
                config=cfg,
                as_of_date=cutoff_date,
            )
        else:
            internal_perf = RegularInternalPerformance(
                available=False,
                count=0,
                recency_weighted_average=None,
                simple_average=None,
                latest_percentage=None,
                previous_percentage=None,
                improvement_delta=None,
                trend="insufficient_data",
            )
            hw_perf = HomeworkPerformanceResult(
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
                reason="no_baseline_exam",
            )

        pred = calculate_subject_next_exam_prediction(
            subject_id=subject_id,
            subject_name=subj_name,
            main_exam_selection=sel,
            regular_internal=internal_perf,
            homework=hw_perf,
            config=cfg,
            target_max_marks=target_max_marks,
        )

        if progress_status and pred.progress_status != progress_status.strip().lower():
            continue
        if confidence_level and pred.confidence_level != confidence_level.strip().lower():
            continue

        baseline = pred.baseline
        computed_items.append(
            {
                "student_id": sid,
                "student_name": stu["full_name"],
                "reg_no": stu["reg_no"],
                "roll_number": stu["roll_number"],
                "subject_id": int(subject_id),
                "subject_name": subj_name,
                "academic_year": target_year,
                "label": "Estimated Next Exam Marks",
                "baseline_marks": round(baseline.marks_obtained, 2) if baseline else None,
                "baseline_max_marks": round(baseline.max_marks, 2) if baseline else None,
                "baseline_percentage": round(baseline.normalized_percentage, 2) if baseline else None,
                "baseline_exam_name": baseline.internal_name if baseline else None,
                "baseline_exam_date": baseline.exam_date.isoformat() if baseline else None,
                "regular_internal_count": pred.regular_internal.count,
                "regular_internal_average": (
                    round(pred.regular_internal.recency_weighted_average, 2)
                    if pred.regular_internal.recency_weighted_average is not None
                    else None
                ),
                "internal_trend": pred.regular_internal.trend,
                "homework_count": pred.homework.eligible_count,
                "homework_score": (
                    round(pred.homework.homework_score, 2)
                    if pred.homework.homework_score is not None
                    else None
                ),
                "homework_trend": pred.homework.trend,
                "predicted_percentage": pred.predicted_percentage,
                "predicted_marks": pred.predicted_marks,
                "predicted_max_marks": pred.predicted_max_marks,
                "expected_change": pred.expected_change,
                "progress_status": pred.progress_status,
                "confidence_level": pred.confidence_level,
                "calculation_status": pred.calculation_status,
                "explanation": pred.explanation,
                "calculated_at": now_utc.isoformat(),
            }
        )

    total_records = len(computed_items)
    total_pages = math.ceil(total_records / page_size) if total_records > 0 else 0
    start_idx = (page - 1) * page_size
    page_items = computed_items[start_idx : start_idx + page_size]

    return {
        "success": True,
        "disclaimer": "Estimated Next Exam Marks — academic progress indicator, not a guaranteed examination result.",
        "school_id": int(school_id),
        "subject": {"id": int(subject_id), "subject_name": subj_name},
        "academic_year": target_year,
        "as_of_date": cutoff_date.isoformat(),
        "class_details": {
            "id": int(class_row["id"]),
            "classname": class_row["classname"],
            "year": class_row["year"],
            "division": class_row["division"],
        },
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_records": total_records,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
        "items": page_items,
    }
