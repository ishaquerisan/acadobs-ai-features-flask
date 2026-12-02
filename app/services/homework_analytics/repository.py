"""SQL Repository Layer for Homework Intelligence Analytics.

Strictly separates MySQL data collection from analytical calculations.
Uses the existing SQLAlchemy `Session` and parameterized `text()` SQL queries
against the verified Acadobs schema (`homeworks`, `homework_assignments`, `subjects`, `students`).

Verified schema facts:
- `homeworks.due_date` is `DATE` (nullable); `homeworks.createdAt` is `DATETIME` (nullable).
- `homeworks.trash` is `TINYINT(1)` (default `0`, nullable).
- `homework_assignments.points` is `INT` (default `0`, nullable): `0` means unmarked; valid marked scores are 1..5.
- `homework_assignments.is_seen` only indicates view state and is NEVER used as completion proof.
- `homework_assignments.updatedAt` is NOT verified as a submission/marking timestamp and is NOT used as one.
- `subjects.subject_name` provides the subject label (nullable join via `homeworks.subject_id`).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session


def fetch_student_identity(
    db: Session,
    student_id: int,
    school_id: int,
) -> Optional[Dict[str, Any]]:
    """Fetch verified student metadata scoped to `school_id`."""
    row = db.execute(
        text(
            """
            SELECT
                s.id,
                s.school_id,
                s.class_id,
                s.guardian_id,
                s.full_name,
                s.reg_no,
                s.roll_number,
                c.classname AS class_name,
                c.division AS class_division
            FROM students s
            LEFT JOIN classes c
                ON c.id = s.class_id
               AND (c.trash IS NULL OR c.trash = 0)
            WHERE s.id = :student_id
              AND s.school_id = :school_id
              AND (s.trash IS NULL OR s.trash = 0)
            LIMIT 1
            """
        ),
        {"student_id": int(student_id), "school_id": int(school_id)},
    ).mappings().first()

    return dict(row) if row is not None else None


def fetch_student_homework_records(
    db: Session,
    student_id: int,
    school_id: int,
    start_date: date,
    end_date: date,
) -> List[Dict[str, Any]]:
    """
    Fetch a student's non-trashed homework assignments within [start_date, end_date]
    for the verified `school_id`.

    Date field rationale:
    - `homeworks.due_date` is the primary date representing when homework is scheduled/due.
    - Because `homeworks.due_date` is nullable in the Acadobs schema, we use
      `COALESCE(h.due_date, DATE(h.createdAt))` to include assignments that lack a due date
      while still preserving the raw `due_date` and `homework_created_at` fields so downstream
      analytics (e.g., workload analysis) can strictly distinguish valid `due_date` rows.
    - `homework_assignments.updatedAt` is deliberately NOT used for filtering or chronology
      because the application does not guarantee it represents submission or marking time.
    """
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
            h.teacher_id,
            h.class_id,
            h.subject_id,
            h.title,
            h.description,
            h.due_date,
            h.type AS homework_type,
            h.createdAt AS homework_created_at,
            subj.subject_name
        FROM homework_assignments ha
        INNER JOIN homeworks h
            ON h.id = ha.homework_id
        LEFT JOIN subjects subj
            ON subj.id = h.subject_id
           AND (subj.trash IS NULL OR subj.trash = 0)
        WHERE ha.student_id = :student_id
          AND h.school_id = :school_id
          AND (h.trash IS NULL OR h.trash = 0)
          AND COALESCE(h.due_date, DATE(h.createdAt)) IS NOT NULL
          AND COALESCE(h.due_date, DATE(h.createdAt)) >= :start_date
          AND COALESCE(h.due_date, DATE(h.createdAt)) <= :end_date
        ORDER BY
            COALESCE(h.due_date, DATE(h.createdAt)) ASC,
            h.id ASC,
            ha.id ASC
        """
    )

    rows = db.execute(
        query,
        {
            "student_id": int(student_id),
            "school_id": int(school_id),
            "start_date": start_date,
            "end_date": end_date,
        },
    ).mappings().all()

    return [dict(row) for row in rows]


def fetch_class_homework_averages(
    db: Session,
    school_id: int,
    homework_ids: Iterable[int],
    min_valid_score: int = 1,
    max_valid_score: int = 5,
) -> Dict[int, Dict[str, Any]]:
    """
    Bulk-fetch class-wide marked homework averages for a set of `homework_id`s
    within the same school (used in the Teacher Analytical View).

    Accuracy rules:
    - Excludes unmarked (`points = 0` or NULL) and out-of-range scores.
    - Excludes trashed homeworks and trashed students.
    - Deduplicates per `(homework_id, student_id)` using the latest `homework_assignments.id`.
    """
    hw_id_list = sorted({int(hid) for hid in homework_ids if hid is not None})
    if not hw_id_list:
        return {}

    query = text(
        """
        SELECT
            ha.id AS assignment_id,
            ha.homework_id,
            ha.student_id,
            ha.points
        FROM homework_assignments ha
        INNER JOIN homeworks h
            ON h.id = ha.homework_id
        INNER JOIN students s
            ON s.id = ha.student_id
        WHERE ha.homework_id IN :homework_ids
          AND h.school_id = :school_id
          AND s.school_id = :school_id
          AND (h.trash IS NULL OR h.trash = 0)
          AND (s.trash IS NULL OR s.trash = 0)
        ORDER BY ha.homework_id ASC, ha.student_id ASC, ha.id ASC
        """
    ).bindparams(bindparam("homework_ids", expanding=True))

    rows = db.execute(
        query,
        {"homework_ids": hw_id_list, "school_id": int(school_id)},
    ).mappings().all()

    # Deduplicate by (homework_id, student_id), keeping latest assignment_id
    latest_per_hw_student: Dict[tuple[int, int], Mapping[str, Any]] = {}
    for row in rows:
        key = (int(row["homework_id"]), int(row["student_id"]))
        prev = latest_per_hw_student.get(key)
        if prev is None or int(row["assignment_id"]) >= int(prev["assignment_id"]):
            latest_per_hw_student[key] = row

    grouped_scores: Dict[int, List[float]] = {hid: [] for hid in hw_id_list}
    assigned_counts: Dict[int, int] = {hid: 0 for hid in hw_id_list}

    for (hid, _sid), row in latest_per_hw_student.items():
        assigned_counts[hid] += 1
        pts = row.get("points")
        if pts is None:
            continue
        try:
            val = float(pts)
        except (TypeError, ValueError):
            continue
        if min_valid_score <= val <= max_valid_score:
            grouped_scores[hid].append(val)

    result: Dict[int, Dict[str, Any]] = {}
    for hid in hw_id_list:
        scores = grouped_scores[hid]
        marked_count = len(scores)
        if marked_count > 0:
            avg_score = round(sum(scores) / marked_count, 2)
            avg_pct = round((avg_score / max_valid_score) * 100.0, 2)
        else:
            avg_score = None
            avg_pct = None
        result[hid] = {
            "homework_id": hid,
            "class_assigned_count": assigned_counts[hid],
            "class_marked_count": marked_count,
            "class_average_score": avg_score,
            "class_average_percentage": avg_pct,
        }

    return result
