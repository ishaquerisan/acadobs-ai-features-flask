"""Snapshot Generation, Retrieval, History/Trends, and Multi-School Orchestration for Teacher Performance."""

from __future__ import annotations

import json
import logging
import math
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig, load_teacher_scoring_config
from app.services.performance_scoring.academic_year import (
    AcademicYearResolutionError,
    month_bounds,
)
from app.services.performance_scoring.snapshot_service import (
    SchoolInactiveError,
    SchoolNotFoundError,
)
from app.services.teacher_performance_scoring.academic_scoring import (
    fetch_and_calculate_teacher_academic_scores,
)
from app.services.teacher_performance_scoring.achievement_scoring import (
    fetch_and_calculate_teacher_achievement_scores,
    school_has_teacher_achievement_activity,
)
from app.services.teacher_performance_scoring.app_engagement_scoring import (
    calculate_teacher_app_engagement_score,
)
from app.services.teacher_performance_scoring.attendance_scoring import (
    fetch_and_calculate_teacher_attendance_scores,
)
from app.services.teacher_performance_scoring.common import (
    fetch_teacher_contexts,
    resolve_teacher_reporting_period,
    to_time,
)
from app.services.teacher_performance_scoring.duty_scoring import (
    fetch_and_calculate_teacher_duty_scores,
)
from app.services.teacher_performance_scoring.homework_scoring import (
    fetch_and_calculate_teacher_homework_scores,
)
from app.services.teacher_performance_scoring.parent_communication_scoring import (
    fetch_and_calculate_teacher_parent_comm_scores,
)
from app.services.teacher_performance_scoring.professional_attendance_scoring import (
    fetch_and_calculate_teacher_professional_attendance_scores,
)
from app.services.teacher_performance_scoring.scoring_calculator import (
    COMPONENT_KEYS,
    ComputedTeacherScore,
    assign_school_competition_ranks,
    combine_teacher_components,
)
from app.services.teacher_performance_scoring.student_progress_scoring import (
    fetch_and_calculate_teacher_progress_scores,
)

logger = logging.getLogger(__name__)

_SORT_COLUMN_MAP: Dict[str, str] = {
    "overall_score": "tps.overall_score",
    "rank_in_school": "tps.rank_in_school",
    "academic_score": "tps.academic_score",
    "homework_score": "tps.homework_score",
    "attendance_score": "tps.attendance_score",
    "student_progress_score": "tps.student_progress_score",
    "parent_communication_score": "tps.parent_communication_score",
    "professional_attendance_score": "tps.professional_attendance_score",
    "duty_score": "tps.duty_score",
    "achievement_score": "tps.achievement_score",
    "app_engagement_score": "tps.app_engagement_score",
}


def _chunked(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _decimal_to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_json_column(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def _to_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return None


def _to_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _get_dialect_name(db: Session) -> str:
    bind = db.get_bind()
    return str(bind.dialect.name).lower() if bind is not None else "mysql"


def _build_upsert_sql(dialect_name: str) -> str:
    columns = """
        school_id, teacher_id, academic_year, score_month,
        period_start, period_end,
        academic_score, homework_score, attendance_score,
        student_progress_score, parent_communication_score, professional_attendance_score,
        duty_score, achievement_score, app_engagement_score,
        academic_contribution, homework_contribution, attendance_contribution,
        student_progress_contribution, parent_communication_contribution,
        professional_attendance_contribution, duty_contribution,
        achievement_contribution, app_engagement_contribution,
        overall_score, effective_weights, component_availability, component_details,
        rank_in_school, calculation_status, calculation_version,
        calculated_at, created_at, updated_at
    """
    placeholders = """
        :school_id, :teacher_id, :academic_year, :score_month,
        :period_start, :period_end,
        :academic_score, :homework_score, :attendance_score,
        :student_progress_score, :parent_communication_score, :professional_attendance_score,
        :duty_score, :achievement_score, :app_engagement_score,
        :academic_contribution, :homework_contribution, :attendance_contribution,
        :student_progress_contribution, :parent_communication_contribution,
        :professional_attendance_contribution, :duty_contribution,
        :achievement_contribution, :app_engagement_contribution,
        :overall_score, :effective_weights, :component_availability, :component_details,
        :rank_in_school, :calculation_status, :calculation_version,
        :calculated_at, :created_at, :updated_at
    """

    if dialect_name == "sqlite":
        return f"""
            INSERT INTO teacher_performance_scores ({columns})
            VALUES ({placeholders})
            ON CONFLICT (school_id, teacher_id, academic_year, score_month)
            DO UPDATE SET
                period_start = excluded.period_start,
                period_end = excluded.period_end,
                academic_score = excluded.academic_score,
                homework_score = excluded.homework_score,
                attendance_score = excluded.attendance_score,
                student_progress_score = excluded.student_progress_score,
                parent_communication_score = excluded.parent_communication_score,
                professional_attendance_score = excluded.professional_attendance_score,
                duty_score = excluded.duty_score,
                achievement_score = excluded.achievement_score,
                app_engagement_score = excluded.app_engagement_score,
                academic_contribution = excluded.academic_contribution,
                homework_contribution = excluded.homework_contribution,
                attendance_contribution = excluded.attendance_contribution,
                student_progress_contribution = excluded.student_progress_contribution,
                parent_communication_contribution = excluded.parent_communication_contribution,
                professional_attendance_contribution = excluded.professional_attendance_contribution,
                duty_contribution = excluded.duty_contribution,
                achievement_contribution = excluded.achievement_contribution,
                app_engagement_contribution = excluded.app_engagement_contribution,
                overall_score = excluded.overall_score,
                effective_weights = excluded.effective_weights,
                component_availability = excluded.component_availability,
                component_details = excluded.component_details,
                rank_in_school = excluded.rank_in_school,
                calculation_status = excluded.calculation_status,
                calculation_version = excluded.calculation_version,
                calculated_at = excluded.calculated_at,
                updated_at = excluded.updated_at
        """

    return f"""
        INSERT INTO teacher_performance_scores ({columns})
        VALUES ({placeholders})
        ON DUPLICATE KEY UPDATE
            period_start = VALUES(period_start),
            period_end = VALUES(period_end),
            academic_score = VALUES(academic_score),
            homework_score = VALUES(homework_score),
            attendance_score = VALUES(attendance_score),
            student_progress_score = VALUES(student_progress_score),
            parent_communication_score = VALUES(parent_communication_score),
            professional_attendance_score = VALUES(professional_attendance_score),
            duty_score = VALUES(duty_score),
            achievement_score = VALUES(achievement_score),
            app_engagement_score = VALUES(app_engagement_score),
            academic_contribution = VALUES(academic_contribution),
            homework_contribution = VALUES(homework_contribution),
            attendance_contribution = VALUES(attendance_contribution),
            student_progress_contribution = VALUES(student_progress_contribution),
            parent_communication_contribution = VALUES(parent_communication_contribution),
            professional_attendance_contribution = VALUES(professional_attendance_contribution),
            duty_contribution = VALUES(duty_contribution),
            achievement_contribution = VALUES(achievement_contribution),
            app_engagement_contribution = VALUES(app_engagement_contribution),
            overall_score = VALUES(overall_score),
            effective_weights = VALUES(effective_weights),
            component_availability = VALUES(component_availability),
            component_details = VALUES(component_details),
            rank_in_school = VALUES(rank_in_school),
            calculation_status = VALUES(calculation_status),
            calculation_version = VALUES(calculation_version),
            calculated_at = VALUES(calculated_at),
            updated_at = VALUES(updated_at)
    """


def _row_params_from_computed(
    item: ComputedTeacherScore,
    academic_year: str,
    score_month: date,
    period_start: date,
    period_end: date,
    calculation_version: str,
    calculated_at: datetime,
) -> Dict[str, Any]:
    return {
        "school_id": item.school_id,
        "teacher_id": item.teacher_id,
        "academic_year": academic_year,
        "score_month": score_month,
        "period_start": period_start,
        "period_end": period_end,
        "academic_score": _decimal_to_float(item.academic_score),
        "homework_score": _decimal_to_float(item.homework_score),
        "attendance_score": _decimal_to_float(item.attendance_score),
        "student_progress_score": _decimal_to_float(item.student_progress_score),
        "parent_communication_score": _decimal_to_float(item.parent_communication_score),
        "professional_attendance_score": _decimal_to_float(item.professional_attendance_score),
        "duty_score": _decimal_to_float(item.duty_score),
        "achievement_score": _decimal_to_float(item.achievement_score),
        "app_engagement_score": _decimal_to_float(item.app_engagement_score),
        "academic_contribution": _decimal_to_float(item.academic_contribution),
        "homework_contribution": _decimal_to_float(item.homework_contribution),
        "attendance_contribution": _decimal_to_float(item.attendance_contribution),
        "student_progress_contribution": _decimal_to_float(item.student_progress_contribution),
        "parent_communication_contribution": _decimal_to_float(item.parent_communication_contribution),
        "professional_attendance_contribution": _decimal_to_float(item.professional_attendance_contribution),
        "duty_contribution": _decimal_to_float(item.duty_contribution),
        "achievement_contribution": _decimal_to_float(item.achievement_contribution),
        "app_engagement_contribution": _decimal_to_float(item.app_engagement_contribution),
        "overall_score": _decimal_to_float(item.overall_score),
        "effective_weights": json.dumps(item.effective_weights, sort_keys=True, default=str),
        "component_availability": json.dumps(item.component_availability, sort_keys=True, default=str),
        "component_details": json.dumps(item.component_details, sort_keys=True, default=str),
        "rank_in_school": item.rank_in_school,
        "calculation_status": item.calculation_status,
        "calculation_version": calculation_version,
        "calculated_at": calculated_at,
        "created_at": calculated_at,
        "updated_at": calculated_at,
    }


def _count_school_active_days(
    db: Session,
    school_id: int,
    period_start: date,
    period_end: date,
) -> int:
    """Count distinct calendar days in the period where any school academic/attendance activity occurred."""
    dates: Set[date] = set()
    queries = (
        """
        SELECT DISTINCT date AS d FROM attendance
        WHERE school_id = :school_id AND (trash IS NULL OR trash = 0)
          AND date >= :period_start AND date <= :period_end
        """,
        """
        SELECT DISTINCT date AS d FROM internal_marks
        WHERE school_id = :school_id AND (trash IS NULL OR trash = 0)
          AND date >= :period_start AND date <= :period_end
        """,
        """
        SELECT DISTINCT DATE(createdAt) AS d FROM homeworks
        WHERE school_id = :school_id AND (trash IS NULL OR trash = 0)
          AND DATE(createdAt) >= :period_start AND DATE(createdAt) <= :period_end
        """,
        """
        SELECT DISTINCT date AS d FROM staff_attendance
        WHERE school_id = :school_id AND (trash IS NULL OR trash = 0)
          AND date >= :period_start AND date <= :period_end
        """,
    )
    params = {"school_id": school_id, "period_start": period_start, "period_end": period_end}
    for q in queries:
        for row in db.execute(text(q), params).mappings().all():
            dt = _to_date(row["d"])
            if dt is not None:
                dates.add(dt)
    return len(dates)


def _reconcile_school_ranks_for_month(
    db: Session,
    school_id: int,
    academic_year: str,
    score_month: date,
) -> None:
    """Recompute exact school-wide & comparison-group competition ranks across all saved rows."""
    rows = db.execute(
        text(
            """
            SELECT id, teacher_id, overall_score, calculation_status, component_details
            FROM teacher_performance_scores
            WHERE school_id = :school_id
              AND academic_year = :academic_year
              AND score_month = :score_month
            ORDER BY overall_score DESC, teacher_id ASC
            """
        ),
        {
            "school_id": school_id,
            "academic_year": academic_year,
            "score_month": score_month,
        },
    ).mappings().all()

    eligible: List[Dict[str, Any]] = []
    by_group: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    updates: List[Dict[str, Any]] = []

    for row in rows:
        details = _parse_json_column(row["component_details"]) or {}
        workload = details.get("workload") if isinstance(details.get("workload"), dict) else {}
        group_name = str(workload.get("comparison_group") or "general_teacher")
        if row["overall_score"] is None or str(row["calculation_status"]) != "completed":
            workload["rank_in_comparison_group"] = None
            details["workload"] = workload
            updates.append(
                {
                    "row_id": int(row["id"]),
                    "rank_in_school": None,
                    "component_details": json.dumps(details, sort_keys=True, default=str),
                }
            )
        else:
            entry = {
                "row_id": int(row["id"]),
                "teacher_id": int(row["teacher_id"]),
                "score": Decimal(str(row["overall_score"])).quantize(Decimal("0.01")),
                "details": details,
                "workload": workload,
                "group": group_name,
                "rank_in_school": None,
                "rank_in_group": None,
            }
            eligible.append(entry)
            by_group[group_name].append(entry)

    # School-wide competition rank
    eligible.sort(key=lambda e: (-e["score"], e["teacher_id"]))
    prev_score: Optional[Decimal] = None
    rank = 0
    for pos, entry in enumerate(eligible, start=1):
        if prev_score is None or entry["score"] != prev_score:
            rank = pos
            prev_score = entry["score"]
        entry["rank_in_school"] = rank

    # Peer comparison-group competition rank
    for group_entries in by_group.values():
        group_entries.sort(key=lambda e: (-e["score"], e["teacher_id"]))
        g_prev: Optional[Decimal] = None
        g_rank = 0
        for pos, entry in enumerate(group_entries, start=1):
            if g_prev is None or entry["score"] != g_prev:
                g_rank = pos
                g_prev = entry["score"]
            entry["rank_in_group"] = g_rank

    for entry in eligible:
        entry["workload"]["rank_in_comparison_group"] = entry["rank_in_group"]
        entry["details"]["workload"] = entry["workload"]
        updates.append(
            {
                "row_id": entry["row_id"],
                "rank_in_school": entry["rank_in_school"],
                "component_details": json.dumps(entry["details"], sort_keys=True, default=str),
            }
        )

    if updates:
        db.execute(
            text(
                """
                UPDATE teacher_performance_scores
                SET rank_in_school = :rank_in_school,
                    component_details = :component_details
                WHERE id = :row_id
                """
            ),
            updates,
        )


def generate_school_teacher_scores(
    db: Session,
    school_id: int,
    score_month: date | str,
    force_recalculate: bool = False,
    teacher_ids: Optional[Sequence[int]] = None,
    config: Optional[TeacherScoringConfig] = None,
    reference_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Calculate and persist monthly performance snapshots for eligible teachers (`users.id`,
    `role='teacher'`) in a single active school.
    """
    started_monotonic = time.perf_counter()
    cfg = config or load_teacher_scoring_config()

    school = db.execute(
        text(
            """
            SELECT id, name, status, trash, education_year_start, teacher_check_in_time
            FROM schools
            WHERE id = :school_id
            LIMIT 1
            """
        ),
        {"school_id": school_id},
    ).mappings().first()

    if not school:
        raise SchoolNotFoundError(f"School with id={school_id} not found")

    if (school["trash"] is not None and int(school["trash"]) != 0) or (
        str(school["status"] or "").lower() != "active"
    ):
        raise SchoolInactiveError(f"School with id={school_id} is not active")

    period = resolve_teacher_reporting_period(
        db=db,
        school_id=school_id,
        school_education_year_start=school["education_year_start"],
        score_month=score_month,
        config=cfg,
    )
    school_check_in_time = to_time(school["teacher_check_in_time"])

    all_teachers = db.execute(
        text(
            """
            SELECT id, name, email, school_id
            FROM users
            WHERE school_id = :school_id
              AND role = 'teacher'
              AND status = 'active'
              AND (trash IS NULL OR trash = 0)
            ORDER BY id ASC
            """
        ),
        {"school_id": school_id},
    ).mappings().all()

    teacher_by_id = {int(t["id"]): t for t in all_teachers}
    if teacher_ids is not None:
        requested_ids = sorted({int(tid) for tid in teacher_ids})
        missing_ids = [tid for tid in requested_ids if tid not in teacher_by_id]
        if missing_ids:
            raise ValueError(
                f"Teacher ID(s) {missing_ids} are not active teachers belonging to school_id={school_id}"
            )
        candidate_teachers = [teacher_by_id[tid] for tid in requested_ids]
        partial_subset = len(candidate_teachers) < len(all_teachers)
    else:
        candidate_teachers = list(all_teachers)
        partial_subset = False

    total_teachers = len(candidate_teachers)

    existing_completed_ids: Set[int] = set()
    if not force_recalculate and total_teachers > 0:
        existing_rows = db.execute(
            text(
                """
                SELECT teacher_id
                FROM teacher_performance_scores
                WHERE school_id = :school_id
                  AND academic_year = :academic_year
                  AND score_month = :score_month
                  AND calculation_status IN ('completed', 'insufficient_data')
                """
            ),
            {
                "school_id": school_id,
                "academic_year": period.academic_year,
                "score_month": period.score_month,
            },
        ).mappings().all()
        existing_completed_ids = {int(r["teacher_id"]) for r in existing_rows}

    target_teachers = [
        t for t in candidate_teachers if force_recalculate or int(t["id"]) not in existing_completed_ids
    ]
    skipped_teachers = total_teachers - len(target_teachers)

    school_has_ach = (
        school_has_teacher_achievement_activity(
            db, school_id, period.period_start, period.period_end
        )
        if target_teachers
        else False
    )
    school_active_days = (
        _count_school_active_days(db, school_id, period.period_start, period.period_end)
        if target_teachers
        else 0
    )

    computed_records: List[ComputedTeacherScore] = []
    errors: List[Dict[str, Any]] = []
    processed_teachers = 0
    successful_teachers = 0
    insufficient_data_teachers = 0
    failed_teachers = 0

    for batch in _chunked(target_teachers, cfg.teacher_batch_size):
        contexts = fetch_teacher_contexts(db, school_id, batch)

        academic_map = fetch_and_calculate_teacher_academic_scores(
            db, school_id, contexts, period.period_start, period.period_end, cfg
        )
        homework_map = fetch_and_calculate_teacher_homework_scores(
            db, school_id, contexts, period.period_start, period.period_end, cfg
        )
        attendance_map = fetch_and_calculate_teacher_attendance_scores(
            db, school_id, contexts, period.period_start, period.period_end, cfg
        )
        progress_map = fetch_and_calculate_teacher_progress_scores(
            db, school_id, contexts, period.period_start, period.period_end, cfg
        )
        parent_comm_map = fetch_and_calculate_teacher_parent_comm_scores(
            db, school_id, contexts, period.period_start, period.period_end, cfg
        )
        prof_att_map = fetch_and_calculate_teacher_professional_attendance_scores(
            db,
            school_id,
            contexts,
            period.period_start,
            period.period_end,
            school_check_in_time,
            cfg,
        )
        duty_map = fetch_and_calculate_teacher_duty_scores(
            db,
            school_id,
            contexts,
            period.period_start,
            period.period_end,
            cfg,
            reference_date=reference_date,
        )
        achievement_map = fetch_and_calculate_teacher_achievement_scores(
            db,
            school_id,
            contexts,
            period.period_start,
            period.period_end,
            cfg,
            school_has_activity=school_has_ach,
        )

        for trow in batch:
            tid = int(trow["id"])
            ctx = contexts[tid]
            processed_teachers += 1
            try:
                engagement = calculate_teacher_app_engagement_score(
                    ctx=ctx,
                    academic=academic_map[tid],
                    homework=homework_map[tid],
                    attendance=attendance_map[tid],
                    student_progress=progress_map[tid],
                    parent_comm=parent_comm_map[tid],
                    duty=duty_map[tid],
                    achievement=achievement_map[tid],
                    school_active_days_count=school_active_days,
                    config=cfg,
                )
                computed = combine_teacher_components(
                    ctx=ctx,
                    academic=academic_map[tid],
                    homework=homework_map[tid],
                    attendance=attendance_map[tid],
                    student_progress=progress_map[tid],
                    parent_comm=parent_comm_map[tid],
                    prof_attendance=prof_att_map[tid],
                    duty=duty_map[tid],
                    achievement=achievement_map[tid],
                    app_engagement=engagement,
                    config=cfg,
                )
                computed_records.append(computed)
            except Exception as exc:
                failed_teachers += 1
                logger.exception(
                    "Failed to compute teacher performance score school_id=%s teacher_id=%s",
                    school_id,
                    tid,
                )
                errors.append({"teacher_id": tid, "error": str(exc)})

    need_db_rank_reconcile = partial_subset or skipped_teachers > 0 or failed_teachers > 0
    if computed_records and not need_db_rank_reconcile:
        assign_school_competition_ranks(computed_records)

    dialect_name = _get_dialect_name(db)
    upsert_stmt = text(_build_upsert_sql(dialect_name))
    calculated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    for batch_computed in _chunked(computed_records, cfg.teacher_batch_size):
        params_list = [
            _row_params_from_computed(
                item=item,
                academic_year=period.academic_year,
                score_month=period.score_month,
                period_start=period.period_start,
                period_end=period.period_end,
                calculation_version=cfg.calculation_version,
                calculated_at=calculated_at,
            )
            for item in batch_computed
        ]
        try:
            with db.begin_nested():
                db.execute(upsert_stmt, params_list)
            for item in batch_computed:
                if item.calculation_status == "insufficient_data":
                    insufficient_data_teachers += 1
                else:
                    successful_teachers += 1
        except Exception as batch_exc:
            logger.warning(
                "Batch UPSERT failed for teacher scores school_id=%s (%s); falling back per teacher",
                school_id,
                batch_exc,
            )
            for item, params in zip(batch_computed, params_list):
                try:
                    with db.begin_nested():
                        db.execute(upsert_stmt, params)
                    if item.calculation_status == "insufficient_data":
                        insufficient_data_teachers += 1
                    else:
                        successful_teachers += 1
                except Exception as teacher_exc:
                    failed_teachers += 1
                    logger.exception(
                        "Failed to persist teacher performance score school_id=%s teacher_id=%s",
                        school_id,
                        item.teacher_id,
                    )
                    errors.append({"teacher_id": item.teacher_id, "error": str(teacher_exc)})

    if computed_records and need_db_rank_reconcile:
        _reconcile_school_ranks_for_month(
            db, school_id, period.academic_year, period.score_month
        )

    db.commit()

    elapsed = round(time.perf_counter() - started_monotonic, 4)
    return {
        "school_id": school_id,
        "academic_year": period.academic_year,
        "score_month": period.score_month,
        "period_start": period.period_start,
        "period_end": period.period_end,
        "total_teachers": total_teachers,
        "processed_teachers": processed_teachers,
        "successful_teachers": successful_teachers,
        "insufficient_data_teachers": insufficient_data_teachers,
        "skipped_teachers": skipped_teachers,
        "failed_teachers": failed_teachers,
        "execution_time": elapsed,
        "calculation_version": cfg.calculation_version,
        "errors": errors,
    }


def _is_missing_table_error(exc: Exception) -> bool:
    """Return True if a SQLAlchemy DB error indicates a missing table (MySQL 1146 / SQLite)."""
    msg = str(exc).lower()
    return (
        "1146" in msg
        or "doesn't exist" in msg
        or "does not exist" in msg
        or "no such table" in msg
    )


def _build_insufficient_data_teacher_detail(
    teacher: Mapping[str, Any],
    *,
    score_month: Optional[date] = None,
    academic_year: Optional[str] = None,
    reason: str = "no_performance_snapshot_available",
    message: str = "Insufficient data: no monthly performance score has been generated for this teacher yet.",
) -> Dict[str, Any]:
    """Build a valid `insufficient_data` detail payload when a teacher has no stored snapshot yet."""
    cfg = load_teacher_scoring_config()
    configured_map = dict(cfg.component_weights)

    components_breakdown: Dict[str, Any] = {}
    unavailable_components: List[Dict[str, Any]] = []
    component_availability: Dict[str, Any] = {}

    for k in COMPONENT_KEYS:
        components_breakdown[k] = {
            "score": None,
            "contribution": None,
            "configured_weight": configured_map.get(k),
            "effective_weight": 0.0,
            "available": False,
            "state": "missing_data",
            "reason": reason,
            "details": {},
        }
        unavailable_components.append(
            {
                "component": k,
                "state": "missing_data",
                "reason": reason,
                "configured_weight": configured_map.get(k),
            }
        )
        component_availability[k] = {
            "available": False,
            "state": "missing_data",
            "reason": reason,
        }

    return {
        "teacher": {
            "id": int(teacher["id"]),
            "name": teacher["name"],
            "email": teacher.get("email"),
            "school_id": int(teacher["school_id"]),
            "comparison_group": None,
            "homeroom_class_id": None,
            "assigned_class_ids": [],
            "assigned_subject_ids": [],
        },
        "school": {
            "id": int(teacher["school_id"]),
            "name": teacher.get("school_name"),
        },
        "academic_year": academic_year,
        "score_month": score_month,
        "period_start": None,
        "period_end": None,
        "overall_score": None,
        "rank_in_school": None,
        "rank_in_comparison_group": None,
        "components": components_breakdown,
        "dashboard_summary": {
            "duties": {
                "eligible_count": 0,
                "completed_count": 0,
                "on_time_count": 0,
                "late_count": 0,
                "pending_excluded_count": 0,
                "overdue_count": 0,
                "items": [],
            },
            "academic_activity": {
                "assessment_count": 0,
                "valid_mark_rows": 0,
                "expected_exam_count": 0,
                "fulfilled_exam_count": 0,
            },
            "homework_activity": {
                "homework_count": 0,
                "submitted_count": 0,
                "reviewed_count": 0,
            },
            "attendance_activity": {
                "session_count": 0,
                "covered_days": 0,
                "expected_days": 0,
            },
            "achievement_activity": {
                "achievement_count": 0,
                "class_level_count": 0,
                "avg_quality_score": None,
            },
            "parent_communication_activity": {
                "parent_queries_count": 0,
                "responded_queries_count": 0,
                "outbound_messages_count": 0,
                "parent_notes_count": 0,
            },
            "unavailable_components": unavailable_components,
            "deduction_reasons": [],
        },
        "effective_weights": {
            "configured": configured_map,
            "effective": {k: 0.0 for k in COMPONENT_KEYS},
        },
        "component_availability": component_availability,
        "component_details": {"reason": reason},
        "monthly_history": [],
        "calculation_status": "insufficient_data",
        "calculation_version": cfg.calculation_version,
        "calculated_at": None,
        "message": message,
    }


def _empty_school_teacher_scores_payload(
    school_id: int,
    score_month: Optional[date],
    academic_year: Optional[str],
    page: int,
    page_size: int,
) -> Dict[str, Any]:
    return {
        "success": True,
        "school_id": school_id,
        "score_month": score_month,
        "academic_year": academic_year,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_records": 0,
            "total_pages": 0,
            "has_next": False,
            "has_previous": page > 1,
        },
        "total_records": 0,
        "items": [],
    }


def get_school_teacher_scores(
    db: Session,
    school_id: int,
    score_month: Optional[date | str] = None,
    academic_year: Optional[str] = None,
    class_id: Optional[int] = None,
    subject_id: Optional[int] = None,
    page: int = 1,
    page_size: int = 20,
    search: Optional[str] = None,
    sort_by: str = "overall_score",
    sort_order: str = "desc",
    calculation_status: Optional[str] = None,
    auto_generate_if_missing: bool = True,
) -> Dict[str, Any]:
    """Paginated retrieval of saved teacher performance snapshots for a school.

    When `score_month` is explicitly requested and no snapshots exist for that
    month yet (and it is not in the future), automatically generates the month's
    snapshots on demand if `auto_generate_if_missing=True`.
    """
    if page < 1:
        raise ValueError("page must be >= 1")
    if page_size < 1 or page_size > 100:
        raise ValueError("page_size must be between 1 and 100")
    if sort_by not in _SORT_COLUMN_MAP:
        raise ValueError(
            f"Invalid sort_by '{sort_by}'. Allowed values: {', '.join(_SORT_COLUMN_MAP.keys())}"
        )
    order_dir = str(sort_order or "desc").strip().lower()
    if order_dir not in ("asc", "desc"):
        raise ValueError("sort_order must be 'asc' or 'desc'")

    resolved_month: Optional[date] = None
    if score_month is not None:
        resolved_month, _ = month_bounds(score_month)
        if auto_generate_if_missing:
            cfg = load_teacher_scoring_config()
            current_month = datetime.now(ZoneInfo(cfg.scheduler_timezone)).date().replace(day=1)
            if resolved_month <= current_month:
                try:
                    existing_month_count = int(
                        db.execute(
                            text(
                                """
                                SELECT COUNT(*)
                                FROM teacher_performance_scores
                                WHERE school_id = :school_id
                                  AND score_month = :score_month
                                """
                            ),
                            {"school_id": school_id, "score_month": resolved_month},
                        ).scalar()
                        or 0
                    )
                except (ProgrammingError, OperationalError) as exc:
                    if _is_missing_table_error(exc):
                        logger.warning(
                            "teacher_performance_scores table missing; returning empty school scores"
                        )
                        return _empty_school_teacher_scores_payload(
                            school_id, resolved_month, academic_year, page, page_size
                        )
                    raise
                if existing_month_count == 0:
                    try:
                        generate_school_teacher_scores(
                            db=db,
                            school_id=school_id,
                            score_month=resolved_month,
                            force_recalculate=False,
                            config=cfg,
                        )
                    except (SchoolNotFoundError, SchoolInactiveError, AcademicYearResolutionError) as exc:
                        logger.warning(
                            "Auto-generation skipped for school_id=%s, score_month=%s: %s",
                            school_id,
                            resolved_month,
                            exc,
                        )
                    except (ProgrammingError, OperationalError) as exc:
                        if _is_missing_table_error(exc):
                            return _empty_school_teacher_scores_payload(
                                school_id, resolved_month, academic_year, page, page_size
                            )
                        raise
    else:
        latest_clauses = ["school_id = :school_id"]
        latest_params: Dict[str, Any] = {"school_id": school_id}
        if academic_year:
            latest_clauses.append("academic_year = :academic_year")
            latest_params["academic_year"] = academic_year.strip()
        try:
            latest_row = db.execute(
                text(
                    f"SELECT MAX(score_month) AS latest_month FROM teacher_performance_scores "
                    f"WHERE {' AND '.join(latest_clauses)}"
                ),
                latest_params,
            ).mappings().first()
        except (ProgrammingError, OperationalError) as exc:
            if _is_missing_table_error(exc):
                logger.warning("teacher_performance_scores table missing; returning empty school scores")
                return _empty_school_teacher_scores_payload(
                    school_id, None, academic_year, page, page_size
                )
            raise
        resolved_month = _to_date(latest_row["latest_month"]) if latest_row else None

    if resolved_month is None:
        return _empty_school_teacher_scores_payload(
            school_id, None, academic_year, page, page_size
        )

    where_clauses = [
        "tps.school_id = :school_id",
        "u.school_id = :school_id",
        "u.role = 'teacher'",
        "(u.trash IS NULL OR u.trash = 0)",
        "tps.score_month = :score_month",
    ]
    params: Dict[str, Any] = {
        "school_id": school_id,
        "score_month": resolved_month,
    }

    if academic_year:
        where_clauses.append("tps.academic_year = :academic_year")
        params["academic_year"] = academic_year.strip()

    if calculation_status:
        where_clauses.append("tps.calculation_status = :calculation_status")
        params["calculation_status"] = calculation_status.strip().lower()

    if search and search.strip():
        params["search_like"] = f"%{search.strip().lower()}%"
        where_clauses.append(
            "(LOWER(u.name) LIKE :search_like OR LOWER(COALESCE(u.email, '')) LIKE :search_like)"
        )

    if class_id is not None:
        params["filter_class_id"] = class_id
        where_clauses.append(
            """
            (
                EXISTS (
                    SELECT 1 FROM staffs st
                    WHERE st.user_id = tps.teacher_id
                      AND st.school_id = :school_id
                      AND (st.trash IS NULL OR st.trash = 0)
                      AND st.class_id = :filter_class_id
                )
                OR EXISTS (
                    SELECT 1 FROM timetables tt
                    WHERE tt.staff_id = tps.teacher_id
                      AND tt.school_id = :school_id
                      AND tt.class_id = :filter_class_id
                )
            )
            """
        )

    if subject_id is not None:
        params["filter_subject_id"] = subject_id
        where_clauses.append(
            """
            (
                EXISTS (
                    SELECT 1 FROM timetables tt
                    WHERE tt.staff_id = tps.teacher_id
                      AND tt.school_id = :school_id
                      AND tt.subject_id = :filter_subject_id
                )
                OR EXISTS (
                    SELECT 1 FROM staff_subjects ss
                    INNER JOIN staffs st ON st.id = ss.staff_id
                    WHERE st.user_id = tps.teacher_id
                      AND ss.school_id = :school_id
                      AND (st.trash IS NULL OR st.trash = 0)
                      AND ss.subject_id = :filter_subject_id
                )
            )
            """
        )

    where_sql = " AND ".join(where_clauses)
    try:
        total_records = int(
            db.execute(
                text(
                    f"""
                    SELECT COUNT(*)
                    FROM teacher_performance_scores tps
                    INNER JOIN users u ON u.id = tps.teacher_id
                    WHERE {where_sql}
                    """
                ),
                params,
            ).scalar()
            or 0
        )
    except (ProgrammingError, OperationalError) as exc:
        if _is_missing_table_error(exc):
            logger.warning("teacher_performance_scores table missing; returning empty school scores")
            return _empty_school_teacher_scores_payload(
                school_id, resolved_month, academic_year, page, page_size
            )
        raise
    total_pages = math.ceil(total_records / page_size) if total_records > 0 else 0
    offset = (page - 1) * page_size

    sort_col = _SORT_COLUMN_MAP[sort_by]
    order_sql = (
        f"CASE WHEN {sort_col} IS NULL THEN 1 ELSE 0 END ASC, "
        f"{sort_col} {order_dir.upper()}, "
        "tps.teacher_id ASC"
    )

    data_params = dict(params)
    data_params["limit"] = page_size
    data_params["offset"] = offset

    rows = db.execute(
        text(
            f"""
            SELECT
                tps.*,
                u.name AS teacher_name,
                u.email AS teacher_email
            FROM teacher_performance_scores tps
            INNER JOIN users u ON u.id = tps.teacher_id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT :limit OFFSET :offset
            """
        ),
        data_params,
    ).mappings().all()

    items: List[Dict[str, Any]] = []
    resolved_academic_year = academic_year
    for row in rows:
        if resolved_academic_year is None:
            resolved_academic_year = row["academic_year"]
        details = _parse_json_column(row["component_details"]) or {}
        workload = details.get("workload") if isinstance(details.get("workload"), dict) else {}
        duty_det = details.get("duty") if isinstance(details.get("duty"), dict) else {}
        items.append(
            {
                "teacher_id": int(row["teacher_id"]),
                "teacher_name": row["teacher_name"],
                "teacher_email": row["teacher_email"],
                "academic_year": row["academic_year"],
                "score_month": _to_date(row["score_month"]),
                "overall_score": _decimal_to_float(row["overall_score"]),
                "rank_in_school": int(row["rank_in_school"]) if row["rank_in_school"] is not None else None,
                "rank_in_comparison_group": workload.get("rank_in_comparison_group"),
                "comparison_group": workload.get("comparison_group"),
                "component_scores": {
                    "academic_score": _decimal_to_float(row["academic_score"]),
                    "homework_score": _decimal_to_float(row["homework_score"]),
                    "attendance_score": _decimal_to_float(row["attendance_score"]),
                    "student_progress_score": _decimal_to_float(row["student_progress_score"]),
                    "parent_communication_score": _decimal_to_float(row["parent_communication_score"]),
                    "professional_attendance_score": _decimal_to_float(row["professional_attendance_score"]),
                    "duty_score": _decimal_to_float(row["duty_score"]),
                    "achievement_score": _decimal_to_float(row["achievement_score"]),
                    "app_engagement_score": _decimal_to_float(row["app_engagement_score"]),
                },
                "duty_summary": {
                    "completed_count": int(duty_det.get("completed_count") or 0),
                    "overdue_count": int(duty_det.get("overdue_count") or 0),
                    "pending_excluded_count": int(duty_det.get("pending_excluded_count") or 0),
                },
                "calculation_status": row["calculation_status"],
                "calculation_version": row["calculation_version"],
                "calculated_at": _to_datetime(row["calculated_at"]),
            }
        )

    return {
        "success": True,
        "school_id": school_id,
        "score_month": resolved_month,
        "academic_year": resolved_academic_year,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_records": total_records,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
        "total_records": total_records,
        "items": items,
    }


def get_teacher_performance_history(
    db: Session,
    teacher_id: int,
    academic_year: Optional[str] = None,
    limit: int = 24,
) -> Dict[str, Any]:
    """Retrieve chronological monthly performance history and score trends for one teacher."""
    teacher = db.execute(
        text(
            """
            SELECT u.id, u.name, u.email, u.school_id, sc.name AS school_name
            FROM users u
            INNER JOIN schools sc ON sc.id = u.school_id
            WHERE u.id = :teacher_id
              AND u.role = 'teacher'
              AND (u.trash IS NULL OR u.trash = 0)
            LIMIT 1
            """
        ),
        {"teacher_id": teacher_id},
    ).mappings().first()

    if not teacher:
        raise LookupError(f"Teacher with id={teacher_id} not found")

    where_clauses = [
        "tps.teacher_id = :teacher_id",
        "tps.school_id = :school_id",
    ]
    params: Dict[str, Any] = {
        "teacher_id": teacher_id,
        "school_id": int(teacher["school_id"]),
        "limit": max(1, min(120, int(limit))),
    }
    if academic_year:
        where_clauses.append("tps.academic_year = :academic_year")
        params["academic_year"] = academic_year.strip()

    try:
        rows = db.execute(
            text(
                f"""
                SELECT tps.*
                FROM teacher_performance_scores tps
                WHERE {' AND '.join(where_clauses)}
                ORDER BY tps.score_month ASC, tps.calculated_at DESC
                LIMIT :limit
                """
            ),
            params,
        ).mappings().all()
    except (ProgrammingError, OperationalError) as exc:
        if _is_missing_table_error(exc):
            logger.warning("teacher_performance_scores table missing; returning empty teacher history")
            rows = []
        else:
            raise

    history_items: List[Dict[str, Any]] = []
    prev_score: Optional[float] = None
    valid_scores: List[float] = []

    for row in rows:
        overall = _decimal_to_float(row["overall_score"])
        delta = round(overall - prev_score, 2) if (overall is not None and prev_score is not None) else None
        if overall is not None:
            prev_score = overall
            valid_scores.append(overall)

        history_items.append(
            {
                "academic_year": row["academic_year"],
                "score_month": _to_date(row["score_month"]),
                "period_start": _to_date(row["period_start"]),
                "period_end": _to_date(row["period_end"]),
                "overall_score": overall,
                "score_change_from_previous": delta,
                "rank_in_school": int(row["rank_in_school"]) if row["rank_in_school"] is not None else None,
                "component_scores": {
                    f"{k}_score": _decimal_to_float(row[f"{k}_score"]) for k in COMPONENT_KEYS
                },
                "calculation_status": row["calculation_status"],
                "calculation_version": row["calculation_version"],
                "calculated_at": _to_datetime(row["calculated_at"]),
            }
        )

    trend_summary = {
        "total_snapshots": len(history_items),
        "latest_overall_score": valid_scores[-1] if valid_scores else None,
        "average_overall_score": round(sum(valid_scores) / len(valid_scores), 2) if valid_scores else None,
        "highest_overall_score": max(valid_scores) if valid_scores else None,
        "lowest_overall_score": min(valid_scores) if valid_scores else None,
    }

    return {
        "teacher": {
            "id": int(teacher["id"]),
            "name": teacher["name"],
            "email": teacher["email"],
            "school_id": int(teacher["school_id"]),
        },
        "school": {
            "id": int(teacher["school_id"]),
            "name": teacher["school_name"],
        },
        "academic_year": academic_year,
        "trend_summary": trend_summary,
        "history": history_items,
    }


def get_teacher_performance_score(
    db: Session,
    teacher_id: int,
    score_month: Optional[date | str] = None,
    academic_year: Optional[str] = None,
    auto_generate_if_missing: bool = True,
) -> Dict[str, Any]:
    """Retrieve complete saved snapshot, dashboard breakdown, audit metadata, and history.

    Handles lack-of-data gracefully: if the teacher exists in `users` but has no saved
    performance snapshot yet (or the snapshot table has not been initialized yet), returns
    a structured `insufficient_data` response instead of raising a 404/500 error.
    """
    teacher = db.execute(
        text(
            """
            SELECT u.id, u.name, u.email, u.school_id, sc.name AS school_name
            FROM users u
            INNER JOIN schools sc ON sc.id = u.school_id
            WHERE u.id = :teacher_id
              AND u.role = 'teacher'
              AND (u.trash IS NULL OR u.trash = 0)
            LIMIT 1
            """
        ),
        {"teacher_id": teacher_id},
    ).mappings().first()

    if not teacher:
        raise LookupError(f"Teacher with id={teacher_id} not found")

    where_clauses = [
        "tps.teacher_id = :teacher_id",
        "u.id = :teacher_id",
        "tps.school_id = u.school_id",
        "u.role = 'teacher'",
        "(u.trash IS NULL OR u.trash = 0)",
    ]
    params: Dict[str, Any] = {"teacher_id": teacher_id}

    normalized_month: Optional[date] = None
    if score_month is not None:
        normalized_month, _ = month_bounds(score_month)
        where_clauses.append("tps.score_month = :score_month")
        params["score_month"] = normalized_month

    if academic_year:
        where_clauses.append("tps.academic_year = :academic_year")
        params["academic_year"] = academic_year.strip()

    try:
        row = db.execute(
            text(
                f"""
                SELECT
                    tps.*,
                    u.name AS teacher_name,
                    u.email AS teacher_email,
                    sc.name AS school_name
                FROM teacher_performance_scores tps
                INNER JOIN users u ON u.id = tps.teacher_id
                INNER JOIN schools sc ON sc.id = tps.school_id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY tps.score_month DESC, tps.calculated_at DESC
                LIMIT 1
                """
            ),
            params,
        ).mappings().first()
    except (ProgrammingError, OperationalError) as exc:
        if _is_missing_table_error(exc):
            logger.warning(
                "teacher_performance_scores table missing when reading teacher_id=%s; returning insufficient_data",
                teacher_id,
            )
            return _build_insufficient_data_teacher_detail(
                teacher,
                score_month=normalized_month,
                academic_year=academic_year.strip() if academic_year else None,
                reason="performance_table_not_initialized",
                message="Insufficient data: teacher performance scoring data is not yet available.",
            )
        raise

    if not row and auto_generate_if_missing and normalized_month is not None:
        cfg = load_teacher_scoring_config()
        current_month = datetime.now(ZoneInfo(cfg.scheduler_timezone)).date().replace(day=1)
        if normalized_month <= current_month:
            try:
                generate_school_teacher_scores(
                    db=db,
                    school_id=int(teacher["school_id"]),
                    score_month=normalized_month,
                    force_recalculate=False,
                    config=cfg,
                    teacher_ids=[teacher_id],
                )
                row = db.execute(
                    text(
                        f"""
                        SELECT
                            tps.*,
                            u.name AS teacher_name,
                            u.email AS teacher_email,
                            sc.name AS school_name
                        FROM teacher_performance_scores tps
                        INNER JOIN users u ON u.id = tps.teacher_id
                        INNER JOIN schools sc ON sc.id = tps.school_id
                        WHERE {' AND '.join(where_clauses)}
                        ORDER BY tps.score_month DESC, tps.calculated_at DESC
                        LIMIT 1
                        """
                    ),
                    params,
                ).mappings().first()
            except (
                SchoolNotFoundError,
                SchoolInactiveError,
                AcademicYearResolutionError,
                ProgrammingError,
                OperationalError,
            ) as exc:
                logger.warning(
                    "Auto-generation skipped for teacher_id=%s, score_month=%s: %s",
                    teacher_id,
                    normalized_month,
                    exc,
                )

    if not row:
        return _build_insufficient_data_teacher_detail(
            teacher,
            score_month=normalized_month,
            academic_year=academic_year.strip() if academic_year else None,
            reason="no_performance_snapshot_available",
            message=(
                f"Insufficient data: no performance score snapshot found for teacher_id={teacher_id}"
                + (
                    f" and score_month={normalized_month.isoformat()}"
                    if normalized_month is not None
                    else ""
                )
                + "."
            ),
        )

    eff_weights = _parse_json_column(row["effective_weights"]) or {}
    availability = _parse_json_column(row["component_availability"]) or {}
    details = _parse_json_column(row["component_details"]) or {}
    workload = details.get("workload") if isinstance(details.get("workload"), dict) else {}

    configured_map = eff_weights.get("configured") or {}
    effective_map = eff_weights.get("effective") or {}

    components_breakdown: Dict[str, Any] = {}
    unavailable_components: List[Dict[str, Any]] = []
    for k in COMPONENT_KEYS:
        avail_info = availability.get(k) or {}
        comp_det = details.get(k) or {}
        score_val = _decimal_to_float(row[f"{k}_score"])
        contrib_val = _decimal_to_float(row[f"{k}_contribution"])
        is_avail = bool(avail_info.get("available", score_val is not None))
        components_breakdown[k] = {
            "score": score_val,
            "contribution": contrib_val,
            "configured_weight": configured_map.get(k),
            "effective_weight": effective_map.get(k, 0.0),
            "available": is_avail,
            "state": avail_info.get("state"),
            "reason": avail_info.get("reason"),
            "details": comp_det,
        }
        if not is_avail:
            unavailable_components.append(
                {
                    "component": k,
                    "state": avail_info.get("state", "missing_data"),
                    "reason": avail_info.get("reason"),
                    "configured_weight": configured_map.get(k),
                }
            )

    history_payload = get_teacher_performance_history(
        db=db,
        teacher_id=teacher_id,
        academic_year=academic_year or row["academic_year"],
        limit=12,
    )

    duty_det = details.get("duty") if isinstance(details.get("duty"), dict) else {}
    hw_det = details.get("homework") if isinstance(details.get("homework"), dict) else {}
    acad_det = details.get("academic") if isinstance(details.get("academic"), dict) else {}
    att_det = details.get("attendance") if isinstance(details.get("attendance"), dict) else {}
    ach_det = details.get("achievement") if isinstance(details.get("achievement"), dict) else {}
    comm_det = (
        details.get("parent_communication")
        if isinstance(details.get("parent_communication"), dict)
        else {}
    )

    return {
        "teacher": {
            "id": int(row["teacher_id"]),
            "name": row["teacher_name"],
            "email": row["teacher_email"],
            "school_id": int(row["school_id"]),
            "comparison_group": workload.get("comparison_group"),
            "homeroom_class_id": workload.get("homeroom_class_id"),
            "assigned_class_ids": workload.get("assigned_class_ids", []),
            "assigned_subject_ids": workload.get("assigned_subject_ids", []),
        },
        "school": {
            "id": int(row["school_id"]),
            "name": row["school_name"],
        },
        "academic_year": row["academic_year"],
        "score_month": _to_date(row["score_month"]),
        "period_start": _to_date(row["period_start"]),
        "period_end": _to_date(row["period_end"]),
        "overall_score": _decimal_to_float(row["overall_score"]),
        "rank_in_school": int(row["rank_in_school"]) if row["rank_in_school"] is not None else None,
        "rank_in_comparison_group": workload.get("rank_in_comparison_group"),
        "components": components_breakdown,
        "dashboard_summary": {
            "duties": {
                "eligible_count": int(duty_det.get("eligible_count") or 0),
                "completed_count": int(duty_det.get("completed_count") or 0),
                "on_time_count": int(duty_det.get("on_time_count") or 0),
                "late_count": int(duty_det.get("late_count") or 0),
                "pending_excluded_count": int(duty_det.get("pending_excluded_count") or 0),
                "overdue_count": int(duty_det.get("overdue_count") or 0),
                "items": duty_det.get("duty_items", []),
            },
            "academic_activity": {
                "assessment_count": int(acad_det.get("assessment_count") or 0),
                "valid_mark_rows": int(acad_det.get("valid_mark_rows") or 0),
                "expected_exam_count": int(acad_det.get("expected_exam_count") or 0),
                "fulfilled_exam_count": int(acad_det.get("fulfilled_exam_count") or 0),
            },
            "homework_activity": {
                "homework_count": int(hw_det.get("homework_count") or 0),
                "submitted_count": int(hw_det.get("submitted_count") or 0),
                "reviewed_count": int(hw_det.get("reviewed_count") or 0),
            },
            "attendance_activity": {
                "session_count": int(att_det.get("session_count") or 0),
                "covered_days": int(att_det.get("covered_days") or 0),
                "expected_days": int(att_det.get("expected_days") or 0),
            },
            "achievement_activity": {
                "achievement_count": int(ach_det.get("achievement_count") or 0),
                "class_level_count": int(ach_det.get("class_level_count") or 0),
                "avg_quality_score": ach_det.get("avg_quality_score"),
            },
            "parent_communication_activity": {
                "parent_queries_count": int(comm_det.get("parent_queries_count") or 0),
                "responded_queries_count": int(comm_det.get("responded_queries_count") or 0),
                "outbound_messages_count": int(comm_det.get("outbound_messages_count") or 0),
                "parent_notes_count": int(comm_det.get("parent_notes_count") or 0),
            },
            "unavailable_components": unavailable_components,
            "deduction_reasons": details.get("deduction_reasons", []),
        },
        "effective_weights": eff_weights,
        "component_availability": availability,
        "component_details": details,
        "monthly_history": history_payload["history"],
        "calculation_status": row["calculation_status"],
        "calculation_version": row["calculation_version"],
        "calculated_at": _to_datetime(row["calculated_at"]),
    }


def generate_all_active_schools_teacher_scores(
    session_factory: Callable[[], Session],
    score_month: date | str,
    force_recalculate: bool = False,
    config: Optional[TeacherScoringConfig] = None,
) -> Dict[str, Any]:
    """Fault-isolated monthly batch generator across all active schools."""
    cfg = config or load_teacher_scoring_config()
    normalized_month, _ = month_bounds(score_month)
    started = time.perf_counter()

    db = session_factory()
    try:
        active_schools = db.execute(
            text(
                """
                SELECT id, name
                FROM schools
                WHERE status = 'active'
                  AND (trash IS NULL OR trash = 0)
                ORDER BY id ASC
                """
            )
        ).mappings().all()
    finally:
        db.close()

    school_results: List[Dict[str, Any]] = []
    failed_schools: List[Dict[str, Any]] = []

    for school in active_schools:
        sid = int(school["id"])
        attempts = 0
        max_attempts = 1 + max(0, cfg.scheduler_max_retries)
        last_error: Optional[str] = None

        while attempts < max_attempts:
            attempts += 1
            school_db = session_factory()
            try:
                summary = generate_school_teacher_scores(
                    db=school_db,
                    school_id=sid,
                    score_month=normalized_month,
                    force_recalculate=force_recalculate,
                    config=cfg,
                )
                school_results.append(summary)
                last_error = None
                break
            except Exception as exc:
                school_db.rollback()
                last_error = str(exc)
                logger.exception(
                    "Monthly teacher scoring failed for school_id=%s (attempt %s/%s)",
                    sid,
                    attempts,
                    max_attempts,
                )
                if attempts < max_attempts and cfg.scheduler_retry_delay_seconds > 0:
                    time.sleep(min(cfg.scheduler_retry_delay_seconds, 5))
            finally:
                school_db.close()

        if last_error is not None:
            failed_schools.append(
                {
                    "school_id": sid,
                    "school_name": school["name"],
                    "error": last_error,
                }
            )

    return {
        "score_month": normalized_month.isoformat(),
        "total_active_schools": len(active_schools),
        "succeeded_schools": len(school_results),
        "failed_schools_count": len(failed_schools),
        "execution_time": round(time.perf_counter() - started, 4),
        "school_summaries": [
            {k: (v.isoformat() if isinstance(v, date) else v) for k, v in s.items()}
            for s in school_results
        ],
        "failed_schools": failed_schools,
    }
