"""Shared utilities, period resolution, and teacher workload context loaders."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.performance_scoring.academic_year import month_bounds, parse_date_value


def safe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        num = float(value)
        if num != num:  # NaN guard
            return None
        return num
    except (TypeError, ValueError):
        return None


def to_date(value: Any) -> Optional[date]:
    return parse_date_value(value)


def to_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            try:
                return datetime.combine(date.fromisoformat(cleaned[:10]), time.min)
            except ValueError:
                return None
    return None


def to_time(value: Any) -> Optional[time]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    if isinstance(value, timedelta):
        total_seconds = int(value.total_seconds()) % 86400
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        return time(hour=hours, minute=minutes, second=seconds)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        # Handle full ISO datetime or HH:MM[:SS]
        if "T" in cleaned or " " in cleaned:
            dt = to_datetime(cleaned)
            if dt is not None:
                return dt.time()
        try:
            parts = cleaned.split(":")
            hour = int(parts[0])
            minute = int(parts[1]) if len(parts) > 1 else 0
            second = int(float(parts[2])) if len(parts) > 2 else 0
            return time(hour=hour, minute=minute, second=second)
        except (ValueError, IndexError):
            return None
    return None


def combine_weighted_submetrics(
    metrics: Mapping[str, Optional[float]],
    weights: Mapping[str, float],
) -> Tuple[Optional[float], Dict[str, float]]:
    """
    Combine available sub-metrics using proportional weight renormalization.
    Unavailable (None) sub-metrics are excluded from the denominator.
    """
    available = [k for k, v in metrics.items() if v is not None and weights.get(k, 0.0) > 0]
    if not available:
        return None, {}
    total_w = sum(weights[k] for k in available)
    if total_w <= 0:
        return None, {}
    effective = {k: weights[k] / total_w for k in available}
    score = sum(float(metrics[k]) * effective[k] for k in available)  # type: ignore[arg-type]
    return round(score, 4), {k: round(w, 6) for k, w in effective.items()}


@dataclass(frozen=True)
class TeacherReportingPeriod:
    """Resolved calendar-month reporting window and academic year for teacher snapshots."""

    school_id: int
    academic_year: str
    score_month: date
    period_start: date
    period_end: date
    academic_year_source: str


def resolve_teacher_reporting_period(
    db: Session,
    school_id: int,
    school_education_year_start: object,
    score_month: date | str,
    config: TeacherScoringConfig,
) -> TeacherReportingPeriod:
    """
    Resolve the monthly reporting period `[first_day, last_day]` and `academic_year`.

    Teacher monthly snapshots always evaluate the target calendar month.
    """
    period_start, period_end = month_bounds(score_month)

    # 1. Check non-trashed exams linked to internal_marks inside the reporting month
    exam_row = db.execute(
        text(
            """
            SELECT e.education_year, COUNT(*) AS cnt
            FROM exams e
            INNER JOIN internal_marks im ON im.exam_id = e.id
            WHERE e.school_id = :school_id
              AND (e.trash IS NULL OR e.trash = 0)
              AND (im.trash IS NULL OR im.trash = 0)
              AND im.date >= :period_start
              AND im.date <= :period_end
              AND e.education_year IS NOT NULL
              AND TRIM(e.education_year) <> ''
            GROUP BY e.education_year
            ORDER BY cnt DESC, e.education_year DESC
            LIMIT 1
            """
        ),
        {
            "school_id": school_id,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().first()

    if exam_row and exam_row["education_year"]:
        return TeacherReportingPeriod(
            school_id=school_id,
            academic_year=str(exam_row["education_year"]).strip(),
            score_month=period_start,
            period_start=period_start,
            period_end=period_end,
            academic_year_source="exams.education_year",
        )

    # 2. Derive from schools.education_year_start or env fallback
    edu_start = parse_date_value(school_education_year_start)
    source = "schools.education_year_start"
    if edu_start is None and config.fallback_education_year_start:
        edu_start = parse_date_value(config.fallback_education_year_start)
        source = "env.EDUCATION_YEAR_START"

    if edu_start is not None:
        start_month = edu_start.month
        if start_month == 1:
            academic_year = str(period_start.year)
        elif period_start.month >= start_month:
            academic_year = f"{period_start.year}-{period_start.year + 1}"
        else:
            academic_year = f"{period_start.year - 1}-{period_start.year}"
    else:
        # Safe Indian/standard school year fallback (April-March) when school has not set education_year_start
        source = "calendar_fallback"
        if period_start.month >= 4:
            academic_year = f"{period_start.year}-{period_start.year + 1}"
        else:
            academic_year = f"{period_start.year - 1}-{period_start.year}"

    return TeacherReportingPeriod(
        school_id=school_id,
        academic_year=academic_year,
        score_month=period_start,
        period_start=period_start,
        period_end=period_end,
        academic_year_source=source,
    )


@dataclass
class TeacherAssignmentContext:
    """Actual class, subject, and timetable responsibilities for a teacher (`users.id`)."""

    teacher_id: int
    school_id: int
    name: str
    homeroom_class_id: Optional[int] = None
    timetable_class_ids: Set[int] = field(default_factory=set)
    timetable_subject_ids: Set[int] = field(default_factory=set)
    timetable_class_subjects: Set[Tuple[int, int]] = field(default_factory=set)
    timetable_weekdays: Set[int] = field(default_factory=set)
    timetable_slot_count: int = 0
    staff_subject_ids: Set[int] = field(default_factory=set)
    class_years: Dict[int, int] = field(default_factory=dict)

    @property
    def assigned_class_ids(self) -> Set[int]:
        classes = set(self.timetable_class_ids)
        if self.homeroom_class_id is not None:
            classes.add(self.homeroom_class_id)
        return classes

    @property
    def assigned_subject_ids(self) -> Set[int]:
        return set(self.timetable_subject_ids) | set(self.staff_subject_ids)

    @property
    def assigned_standards(self) -> Set[int]:
        return {self.class_years[cid] for cid in self.assigned_class_ids if cid in self.class_years}

    @property
    def comparison_group(self) -> str:
        has_homeroom = self.homeroom_class_id is not None
        has_subjects = bool(self.timetable_class_subjects or self.assigned_subject_ids)
        if has_homeroom and has_subjects:
            return "homeroom_and_subject"
        if has_homeroom:
            return "homeroom_only"
        if has_subjects:
            return "subject_teacher"
        return "general_teacher"


def fetch_teacher_contexts(
    db: Session,
    school_id: int,
    teacher_rows: Iterable[Mapping[str, Any]],
) -> Dict[int, TeacherAssignmentContext]:
    """
    Bulk-load homeroom (`staffs`), subject (`staff_subjects`), and `timetables`
    assignments for a list of teacher `users` rows in a school.
    """
    contexts: Dict[int, TeacherAssignmentContext] = {}
    for row in teacher_rows:
        tid = int(row["id"])
        contexts[tid] = TeacherAssignmentContext(
            teacher_id=tid,
            school_id=school_id,
            name=str(row.get("name") or ""),
        )

    teacher_ids = list(contexts.keys())
    if not teacher_ids:
        return contexts

    # 1. Homeroom class & staffs.id linkage
    staff_rows = db.execute(
        text(
            """
            SELECT id AS staff_record_id, user_id, class_id
            FROM staffs
            WHERE school_id = :school_id
              AND user_id IN :teacher_ids
              AND (trash IS NULL OR trash = 0)
            ORDER BY id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {"school_id": school_id, "teacher_ids": teacher_ids},
    ).mappings().all()

    staff_record_to_user: Dict[int, int] = {}
    for srow in staff_rows:
        uid = int(srow["user_id"])
        staff_record_to_user[int(srow["staff_record_id"])] = uid
        if srow["class_id"] is not None and uid in contexts:
            contexts[uid].homeroom_class_id = int(srow["class_id"])

    # 2. staff_subjects (staff_subjects.staff_id -> staffs.id)
    if staff_record_to_user:
        ss_rows = db.execute(
            text(
                """
                SELECT staff_id, subject_id
                FROM staff_subjects
                WHERE school_id = :school_id
                  AND staff_id IN :staff_record_ids
                """
            ).bindparams(bindparam("staff_record_ids", expanding=True)),
            {"school_id": school_id, "staff_record_ids": list(staff_record_to_user.keys())},
        ).mappings().all()
        for ss in ss_rows:
            uid = staff_record_to_user.get(int(ss["staff_id"]))
            if uid is not None and ss["subject_id"] is not None:
                contexts[uid].staff_subject_ids.add(int(ss["subject_id"]))

    # 3. timetables (timetables.staff_id -> users.id)
    tt_rows = db.execute(
        text(
            """
            SELECT staff_id, class_id, subject_id, day_of_week
            FROM timetables
            WHERE school_id = :school_id
              AND staff_id IN :teacher_ids
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {"school_id": school_id, "teacher_ids": teacher_ids},
    ).mappings().all()
    for tt in tt_rows:
        uid = int(tt["staff_id"])
        if uid not in contexts:
            continue
        ctx = contexts[uid]
        ctx.timetable_slot_count += 1
        if tt["class_id"] is not None:
            ctx.timetable_class_ids.add(int(tt["class_id"]))
        if tt["subject_id"] is not None:
            ctx.timetable_subject_ids.add(int(tt["subject_id"]))
        if tt["class_id"] is not None and tt["subject_id"] is not None:
            ctx.timetable_class_subjects.add((int(tt["class_id"]), int(tt["subject_id"])))
        if tt["day_of_week"] is not None:
            ctx.timetable_weekdays.add(int(tt["day_of_week"]))

    # 4. Class years (standards) for all referenced classes
    all_class_ids: Set[int] = set()
    for ctx in contexts.values():
        all_class_ids.update(ctx.assigned_class_ids)

    if all_class_ids:
        class_rows = db.execute(
            text(
                """
                SELECT id, year
                FROM classes
                WHERE school_id = :school_id
                  AND id IN :class_ids
                  AND (trash IS NULL OR trash = 0)
                """
            ).bindparams(bindparam("class_ids", expanding=True)),
            {"school_id": school_id, "class_ids": sorted(all_class_ids)},
        ).mappings().all()
        year_map = {int(r["id"]): int(r["year"]) for r in class_rows if r["year"] is not None}
        for ctx in contexts.values():
            for cid in ctx.assigned_class_ids:
                if cid in year_map:
                    ctx.class_years[cid] = year_map[cid]

    return contexts


def fetch_class_active_student_counts(
    db: Session,
    school_id: int,
    class_ids: Iterable[int],
) -> Dict[int, int]:
    """
    Return `{class_id: active_student_count}` for regular classes (`students.class_id`)
    and special classes (`special_class_students` when `students.class_id` has none).
    """
    cid_list = sorted({int(c) for c in class_ids if c is not None})
    if not cid_list:
        return {}

    counts: Dict[int, int] = {cid: 0 for cid in cid_list}

    reg_rows = db.execute(
        text(
            """
            SELECT class_id, COUNT(DISTINCT id) AS cnt
            FROM students
            WHERE school_id = :school_id
              AND class_id IN :class_ids
              AND status = 'active'
              AND (alumni IS NULL OR alumni = 0)
              AND (trash IS NULL OR trash = 0)
            GROUP BY class_id
            """
        ).bindparams(bindparam("class_ids", expanding=True)),
        {"school_id": school_id, "class_ids": cid_list},
    ).mappings().all()
    for r in reg_rows:
        counts[int(r["class_id"])] = int(r["cnt"] or 0)

    zero_cids = [cid for cid, cnt in counts.items() if cnt == 0]
    if zero_cids:
        try:
            sp_rows = db.execute(
                text(
                    """
                    SELECT scs.class_id, COUNT(DISTINCT scs.student_id) AS cnt
                    FROM special_class_students scs
                    INNER JOIN students s ON s.id = scs.student_id
                    WHERE scs.class_id IN :class_ids
                      AND s.school_id = :school_id
                      AND s.status = 'active'
                      AND (s.alumni IS NULL OR s.alumni = 0)
                      AND (s.trash IS NULL OR s.trash = 0)
                    GROUP BY scs.class_id
                    """
                ).bindparams(bindparam("class_ids", expanding=True)),
                {"school_id": school_id, "class_ids": zero_cids},
            ).mappings().all()
            for r in sp_rows:
                counts[int(r["class_id"])] = int(r["cnt"] or 0)
        except Exception:
            # Some minimal test schemas may not include special_class_students
            pass

    return counts
