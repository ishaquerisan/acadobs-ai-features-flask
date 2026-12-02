"""Student marks and homework retrieval repository for Next Exam Mark Prediction.

Strictly isolates SQL data collection from analytical calculations.
Enforces:
- School, student, class, subject, and academic-year isolation.
- Exclusion of trashed records (`trash IS NULL OR trash = 0`).
- Anti-data-leakage cutoff (`assessment_date <= as_of_date` and `homework_date <= as_of_date`).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session


def parse_date_safe(value: Any) -> Optional[date]:
    """Safely convert DATE, DATETIME, or ISO string to `datetime.date`."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return date.fromisoformat(cleaned[:10])
        except ValueError:
            return None
    return None


def fetch_student_context(
    db: Session,
    student_id: int,
    school_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch active student identity along with school and class metadata."""
    where_school = "AND s.school_id = :school_id" if school_id is not None else ""
    params: Dict[str, Any] = {"student_id": int(student_id)}
    if school_id is not None:
        params["school_id"] = int(school_id)

    row = db.execute(
        text(
            f"""
            SELECT
                s.id,
                s.school_id,
                s.class_id,
                s.guardian_id,
                s.full_name,
                s.reg_no,
                s.roll_number,
                c.classname,
                c.year AS class_year,
                c.division AS class_division,
                sc.name AS school_name,
                sc.education_year_start
            FROM students s
            INNER JOIN schools sc
                ON sc.id = s.school_id
               AND (sc.trash IS NULL OR sc.trash = 0)
            LEFT JOIN classes c
                ON c.id = s.class_id
               AND (c.trash IS NULL OR c.trash = 0)
            WHERE s.id = :student_id
              {where_school}
              AND (s.trash IS NULL OR s.trash = 0)
            LIMIT 1
            """
        ),
        params,
    ).mappings().first()

    return dict(row) if row is not None else None


def resolve_student_academic_year(
    db: Session,
    school_id: int,
    education_year_start: Any,
    as_of_date: date,
    fallback_education_year_start: Optional[str] = None,
) -> tuple[str, Optional[date]]:
    """
    Resolve `(academic_year_label, academic_year_start_date)` for a school.

    Uses `schools.education_year_start` (or `fallback_education_year_start`), and checks
    non-trashed `exams.education_year` for the canonical label.
    """
    year_start = parse_date_safe(education_year_start)
    if year_start is None and fallback_education_year_start:
        year_start = parse_date_safe(fallback_education_year_start)

    # Try to find latest exam education_year for this school on or before as_of_date
    exam_params: Dict[str, Any] = {
        "school_id": int(school_id),
        "as_of_date": as_of_date,
    }
    date_filter = "AND im.date <= :as_of_date"
    if year_start is not None and year_start <= as_of_date:
        date_filter += " AND im.date >= :year_start"
        exam_params["year_start"] = year_start

    exam_row = db.execute(
        text(
            f"""
            SELECT e.education_year, COUNT(*) AS cnt
            FROM exams e
            INNER JOIN internal_marks im
                ON im.exam_id = e.id
            WHERE e.school_id = :school_id
              AND (e.trash IS NULL OR e.trash = 0)
              AND (im.trash IS NULL OR im.trash = 0)
              {date_filter}
              AND e.education_year IS NOT NULL
              AND TRIM(e.education_year) <> ''
            GROUP BY e.education_year
            ORDER BY cnt DESC, e.education_year DESC
            LIMIT 1
            """
        ),
        exam_params,
    ).mappings().first()

    if exam_row and exam_row["education_year"]:
        return str(exam_row["education_year"]).strip(), year_start

    if year_start is not None:
        label = (
            str(year_start.year)
            if year_start.month == 1
            else f"{year_start.year}-{year_start.year + 1}"
        )
        return label, year_start

    # Safe fallback from as_of_date (June-May academic cycle)
    if as_of_date.month >= 6:
        return f"{as_of_date.year}-{as_of_date.year + 1}", None
    return f"{as_of_date.year - 1}-{as_of_date.year}", None


def fetch_student_marks_rows(
    db: Session,
    school_id: int,
    student_id: int,
    as_of_date: date,
    class_id: Optional[int] = None,
    subject_id: Optional[int] = None,
    academic_year: Optional[str] = None,
    academic_year_start: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """
    Retrieve all non-trashed `marks` + `internal_marks` (+ `exams`, `subjects`) rows
    for a student up to `as_of_date` (no future data leakage).

    Enforces:
    - `im.school_id = :school_id`
    - `im.trash IS NULL OR im.trash = 0`
    - `im.date <= :as_of_date`
    - Optional `im.class_id = :class_id`, `im.subject_id = :subject_id`
    - When `im.exam_id IS NOT NULL`, linked `exams` row must belong to the same school,
      be non-trashed, and (when `academic_year` is provided) match `e.education_year`.
    - When `academic_year_start` is provided, excludes records before `academic_year_start`.
    """
    filters = [
        "m.student_id = :student_id",
        "im.school_id = :school_id",
        "(im.trash IS NULL OR im.trash = 0)",
        "im.date <= :as_of_date",
        "("
        "  im.exam_id IS NULL "
        "  OR (e.id IS NOT NULL AND e.school_id = :school_id AND (e.trash IS NULL OR e.trash = 0))"
        ")",
    ]
    params: Dict[str, Any] = {
        "student_id": int(student_id),
        "school_id": int(school_id),
        "as_of_date": as_of_date,
    }

    if class_id is not None:
        filters.append("im.class_id = :class_id")
        params["class_id"] = int(class_id)

    if subject_id is not None:
        filters.append("im.subject_id = :subject_id")
        params["subject_id"] = int(subject_id)

    if academic_year_start is not None:
        filters.append("im.date >= :academic_year_start")
        params["academic_year_start"] = academic_year_start

    if academic_year is not None and academic_year.strip():
        filters.append(
            "(im.exam_id IS NULL OR e.education_year IS NULL OR TRIM(e.education_year) = '' "
            "OR e.education_year = :academic_year)"
        )
        params["academic_year"] = academic_year.strip()

    where_sql = " AND ".join(filters)
    query = text(
        f"""
        SELECT
            m.id AS mark_id,
            m.internal_id,
            m.student_id,
            m.marks_obtained,
            m.status AS mark_status,
            im.school_id,
            im.class_id,
            im.subject_id,
            im.internal_name,
            im.max_marks,
            im.date AS assessment_date,
            im.exam_id,
            e.exam_name,
            e.education_year,
            subj.subject_name
        FROM marks m
        INNER JOIN internal_marks im
            ON im.id = m.internal_id
        LEFT JOIN exams e
            ON e.id = im.exam_id
        LEFT JOIN subjects subj
            ON subj.id = im.subject_id
           AND (subj.trash IS NULL OR subj.trash = 0)
        WHERE {where_sql}
        ORDER BY im.subject_id ASC, im.date ASC, im.id ASC, m.id ASC
        """
    )

    rows = db.execute(query, params).mappings().all()
    return [dict(r) for r in rows]


def fetch_student_post_exam_homeworks(
    db: Session,
    school_id: int,
    student_id: int,
    subject_id: int,
    after_date: date,
    as_of_date: date,
    class_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch non-trashed homework assignments for one student & subject strictly after
    `after_date` and on/before `as_of_date`.

    Date rule:
    - Uses `COALESCE(h.due_date, DATE(h.createdAt))` so homeworks with a null `due_date`
      still resolve deterministically to their assignment creation date, while preserving
      the raw `due_date` for overdue/metadata inspection.
    - Strictly filters `> :after_date` and `<= :as_of_date` to exclude pre-exam homework
      and future homework (anti-data-leakage).
    - Strictly scopes to `h.subject_id = :subject_id`, `h.school_id = :school_id`,
      and `ha.student_id = :student_id` (and `h.class_id = :class_id` when provided)
      so students are never penalized for unassigned or cross-subject homework.
    """
    filters = [
        "ha.student_id = :student_id",
        "h.school_id = :school_id",
        "h.subject_id = :subject_id",
        "(h.trash IS NULL OR h.trash = 0)",
        "COALESCE(h.due_date, DATE(h.createdAt)) IS NOT NULL",
        "COALESCE(h.due_date, DATE(h.createdAt)) > :after_date",
        "COALESCE(h.due_date, DATE(h.createdAt)) <= :as_of_date",
    ]
    params: Dict[str, Any] = {
        "student_id": int(student_id),
        "school_id": int(school_id),
        "subject_id": int(subject_id),
        "after_date": after_date,
        "as_of_date": as_of_date,
    }
    if class_id is not None:
        filters.append("h.class_id = :class_id")
        params["class_id"] = int(class_id)

    where_sql = " AND ".join(filters)
    query = text(
        f"""
        SELECT
            ha.id AS assignment_id,
            ha.homework_id,
            ha.student_id,
            ha.points,
            ha.remarks,
            ha.solved_file,
            ha.is_seen,
            ha.createdAt AS assignment_created_at,
            h.school_id,
            h.class_id,
            h.subject_id,
            h.title,
            h.due_date,
            h.type AS homework_type,
            h.createdAt AS homework_created_at
        FROM homework_assignments ha
        INNER JOIN homeworks h
            ON h.id = ha.homework_id
        WHERE {where_sql}
        ORDER BY COALESCE(h.due_date, DATE(h.createdAt)) ASC, h.id ASC, ha.id ASC
        """
    )

    rows = db.execute(query, params).mappings().all()
    return [dict(r) for r in rows]


def fetch_subject_names(
    db: Session,
    subject_ids: Iterable[int],
) -> Dict[int, str]:
    """Fetch subject names for a set of subject IDs."""
    ids = sorted({int(sid) for sid in subject_ids if sid is not None})
    if not ids:
        return {}
    query = text(
        """
        SELECT id, subject_name
        FROM subjects
        WHERE id IN :subject_ids
        """
    ).bindparams(bindparam("subject_ids", expanding=True))
    rows = db.execute(query, {"subject_ids": ids}).mappings().all()
    return {int(r["id"]): str(r["subject_name"]) for r in rows if r.get("subject_name")}


def fetch_active_students_in_class(
    db: Session,
    school_id: int,
    class_id: int,
    search: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch all non-trashed active students belonging to a class in a school."""
    where_clauses = [
        "s.school_id = :school_id",
        "s.class_id = :class_id",
        "(s.trash IS NULL OR s.trash = 0)",
        "(s.status IS NULL OR LOWER(s.status) = 'active')",
    ]
    params: Dict[str, Any] = {"school_id": int(school_id), "class_id": int(class_id)}
    if search and search.strip():
        where_clauses.append(
            "(LOWER(s.full_name) LIKE :search OR LOWER(COALESCE(s.reg_no, '')) LIKE :search "
            "OR CAST(s.roll_number AS CHAR) LIKE :search)"
        )
        params["search"] = f"%{search.strip().lower()}%"

    rows = db.execute(
        text(
            f"""
            SELECT
                s.id,
                s.school_id,
                s.class_id,
                s.full_name,
                s.reg_no,
                s.roll_number
            FROM students s
            WHERE {' AND '.join(where_clauses)}
            ORDER BY s.roll_number ASC, s.full_name ASC, s.id ASC
            """
        ),
        params,
    ).mappings().all()
    return [dict(r) for r in rows]


def fetch_class_subject_marks_bulk(
    db: Session,
    school_id: int,
    class_id: int,
    subject_id: int,
    student_ids: Iterable[int],
    as_of_date: date,
    academic_year: Optional[str] = None,
    academic_year_start: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """Bulk-fetch non-trashed marks for a batch of students in one class & subject (no N+1)."""
    sid_list = sorted({int(s) for s in student_ids if s is not None})
    if not sid_list:
        return []

    filters = [
        "m.student_id IN :student_ids",
        "im.school_id = :school_id",
        "im.class_id = :class_id",
        "im.subject_id = :subject_id",
        "(im.trash IS NULL OR im.trash = 0)",
        "im.date <= :as_of_date",
        "("
        "  im.exam_id IS NULL "
        "  OR (e.id IS NOT NULL AND e.school_id = :school_id AND (e.trash IS NULL OR e.trash = 0))"
        ")",
    ]
    params: Dict[str, Any] = {
        "student_ids": sid_list,
        "school_id": int(school_id),
        "class_id": int(class_id),
        "subject_id": int(subject_id),
        "as_of_date": as_of_date,
    }
    if academic_year_start is not None:
        filters.append("im.date >= :academic_year_start")
        params["academic_year_start"] = academic_year_start
    if academic_year is not None and academic_year.strip():
        filters.append(
            "(im.exam_id IS NULL OR e.education_year IS NULL OR TRIM(e.education_year) = '' "
            "OR e.education_year = :academic_year)"
        )
        params["academic_year"] = academic_year.strip()

    query = text(
        f"""
        SELECT
            m.id AS mark_id,
            m.internal_id,
            m.student_id,
            m.marks_obtained,
            m.status AS mark_status,
            im.school_id,
            im.class_id,
            im.subject_id,
            im.internal_name,
            im.max_marks,
            im.date AS assessment_date,
            im.exam_id,
            e.exam_name,
            e.education_year,
            subj.subject_name
        FROM marks m
        INNER JOIN internal_marks im
            ON im.id = m.internal_id
        LEFT JOIN exams e
            ON e.id = im.exam_id
        LEFT JOIN subjects subj
            ON subj.id = im.subject_id
           AND (subj.trash IS NULL OR subj.trash = 0)
        WHERE {' AND '.join(filters)}
        ORDER BY m.student_id ASC, im.date ASC, im.id ASC, m.id ASC
        """
    ).bindparams(bindparam("student_ids", expanding=True))

    rows = db.execute(query, params).mappings().all()
    return [dict(r) for r in rows]


def fetch_class_subject_homeworks_bulk(
    db: Session,
    school_id: int,
    class_id: int,
    subject_id: int,
    student_ids: Iterable[int],
    after_date: date,
    as_of_date: date,
) -> List[Dict[str, Any]]:
    """Bulk-fetch non-trashed homeworks for a batch of students in one class & subject (no N+1)."""
    sid_list = sorted({int(s) for s in student_ids if s is not None})
    if not sid_list:
        return []

    query = text(
        """
        SELECT
            ha.id AS assignment_id,
            ha.homework_id,
            ha.student_id,
            ha.points,
            ha.remarks,
            ha.solved_file,
            ha.is_seen,
            ha.createdAt AS assignment_created_at,
            h.school_id,
            h.class_id,
            h.subject_id,
            h.title,
            h.due_date,
            h.type AS homework_type,
            h.createdAt AS homework_created_at
        FROM homework_assignments ha
        INNER JOIN homeworks h
            ON h.id = ha.homework_id
        WHERE ha.student_id IN :student_ids
          AND h.school_id = :school_id
          AND h.class_id = :class_id
          AND h.subject_id = :subject_id
          AND (h.trash IS NULL OR h.trash = 0)
          AND COALESCE(h.due_date, DATE(h.createdAt)) IS NOT NULL
          AND COALESCE(h.due_date, DATE(h.createdAt)) > :after_date
          AND COALESCE(h.due_date, DATE(h.createdAt)) <= :as_of_date
        ORDER BY ha.student_id ASC, COALESCE(h.due_date, DATE(h.createdAt)) ASC, h.id ASC, ha.id ASC
        """
    ).bindparams(bindparam("student_ids", expanding=True))

    rows = db.execute(
        query,
        {
            "student_ids": sid_list,
            "school_id": int(school_id),
            "class_id": int(class_id),
            "subject_id": int(subject_id),
            "after_date": after_date,
            "as_of_date": as_of_date,
        },
    ).mappings().all()
    return [dict(r) for r in rows]
