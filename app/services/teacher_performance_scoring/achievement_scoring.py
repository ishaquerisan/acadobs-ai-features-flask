"""Component H: Achievement Recording Scoring (10% base weight).

Authoritative attribution & fairness rules:
- Uses `achievements.recorded_by` (= `users.id`) to identify the recording teacher.
- Counts EACH valid achievement record ONLY ONCE per teacher regardless of how many students
  are linked in `student_achievement`.
- Supports class-level achievements (`achievements.class_id IS NOT NULL`, `level = 'class'`,
  or linked students).
- Excludes deleted (`trash != 0`) achievements and deleted `student_achievement` links.
- Never credits administrator-recorded achievements to a teacher.
- Measures documentation quality & completeness (title/category/level/date, description,
  awarding body, class/student linkage, and proof/remarks) rather than raw volume.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    to_date,
)

_VALID_CATEGORIES = {"academic", "sports", "arts", "other"}
_VALID_LEVELS = {"class", "school", "district", "state", "national", "international"}


@dataclass(frozen=True)
class TeacherAchievementResult:
    available: bool
    score: Optional[float]
    achievement_count: int = 0
    class_level_count: int = 0
    invalid_records_ignored: int = 0
    avg_quality_score: Optional[float] = None
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def score_single_achievement_quality(
    row: Mapping[str, Any],
    config: TeacherScoringConfig,
) -> Optional[float]:
    """
    Compute 0-100 documentation quality score for one unique achievement record.
    Returns None if core identity fields (`title` or `date`) are missing/invalid.
    """
    title = str(row.get("title") or "").strip()
    ach_date = to_date(row.get("achievement_date"))
    if not title or ach_date is None:
        return None

    category = str(row.get("category") or "").strip().lower()
    level = str(row.get("level") or "").strip().lower()
    description = str(row.get("description") or "").strip()
    awarding_body = str(row.get("awarding_body") or "").strip()
    class_id = row.get("class_id")
    linked_students = int(row.get("linked_student_count") or 0)
    proof_or_remarks_count = int(row.get("proof_or_remarks_count") or 0)

    # 1. Core metadata (40 pts default): title + date + valid category + valid level
    core_per_part = config.achievement_core_points / 4.0
    score = core_per_part * 2.0  # title + date validated
    if category in _VALID_CATEGORIES:
        score += core_per_part
    if level in _VALID_LEVELS:
        score += core_per_part

    # 2. Description quality (20 pts full / 10 pts partial)
    if len(description) >= 15:
        score += config.achievement_description_full_points
    elif len(description) >= 3:
        score += config.achievement_description_partial_points

    # 3. Awarding body (15 pts)
    if len(awarding_body) >= 2:
        score += config.achievement_awarding_body_points

    # 4. Participant or class linkage (20 pts - counted ONCE per achievement!)
    if class_id is not None or linked_students > 0:
        score += config.achievement_linkage_points

    # 5. Supporting proof or remarks (5 pts)
    if proof_or_remarks_count > 0 or (class_id is not None and len(description) >= 15):
        score += config.achievement_proof_or_remarks_points

    return round(min(score, 100.0), 2)


def calculate_teacher_achievement_score(
    achievement_rows: Sequence[Mapping[str, Any]],
    config: TeacherScoringConfig,
    school_has_achievement_activity: bool = True,
) -> TeacherAchievementResult:
    """Pure deterministic computation of Component H for one teacher."""
    # Deduplicate strictly by achievement_id so each achievement counts once
    deduped: Dict[int, Mapping[str, Any]] = {}
    for row in achievement_rows:
        ach_id = row.get("achievement_id")
        if ach_id is None:
            continue
        deduped[int(ach_id)] = row

    quality_scores: List[float] = []
    class_level_count = 0
    invalid_ignored = 0
    active_dates: Set[date] = set()
    missing_desc = 0
    missing_body = 0
    missing_linkage = 0

    for row in deduped.values():
        q_score = score_single_achievement_quality(row, config)
        if q_score is None:
            invalid_ignored += 1
            continue

        quality_scores.append(q_score)
        if row.get("class_id") is not None or str(row.get("level") or "").strip().lower() == "class":
            class_level_count += 1

        dt = to_date(row.get("created_at")) or to_date(row.get("achievement_date"))
        if dt is not None:
            active_dates.add(dt)

        if len(str(row.get("description") or "").strip()) < 15:
            missing_desc += 1
        if len(str(row.get("awarding_body") or "").strip()) < 2:
            missing_body += 1
        if row.get("class_id") is None and int(row.get("linked_student_count") or 0) == 0:
            missing_linkage += 1

    if not quality_scores:
        if invalid_ignored > 0:
            return TeacherAchievementResult(
                available=True,
                score=0.0,
                achievement_count=0,
                invalid_records_ignored=invalid_ignored,
                deduction_reasons=[
                    f"{invalid_ignored} achievement record(s) had missing required fields (title/date)."
                ],
                reason="invalid_teacher_achievements",
            )
        if not config.achievement_penalize_zero_records:
            return TeacherAchievementResult(
                available=False,
                score=None,
                achievement_count=0,
                invalid_records_ignored=0,
                reason="no_teacher_achievements_in_period",
            )
        if config.achievement_require_school_activity_for_zero and not school_has_achievement_activity:
            return TeacherAchievementResult(
                available=False,
                score=None,
                achievement_count=0,
                invalid_records_ignored=invalid_ignored,
                reason="no_school_achievement_activity",
            )
        return TeacherAchievementResult(
            available=True,
            score=0.0,
            achievement_count=0,
            invalid_records_ignored=invalid_ignored,
            deduction_reasons=["No valid achievements recorded during an active school achievement period."],
            reason="zero_teacher_achievements",
        )

    avg_quality = round(sum(quality_scores) / len(quality_scores), 4)
    reasons: List[str] = []
    if missing_desc > 0:
        reasons.append(f"{missing_desc} achievement record(s) had brief or missing descriptions.")
    if missing_body > 0:
        reasons.append(f"{missing_body} achievement record(s) lacked an awarding body.")
    if missing_linkage > 0:
        reasons.append(f"{missing_linkage} achievement record(s) had no linked class or student participants.")

    return TeacherAchievementResult(
        available=True,
        score=avg_quality,
        achievement_count=len(quality_scores),
        class_level_count=class_level_count,
        invalid_records_ignored=invalid_ignored,
        avg_quality_score=round(avg_quality, 2),
        active_dates=active_dates,
        deduction_reasons=reasons,
    )


def school_has_teacher_achievement_activity(
    db: Session,
    school_id: int,
    period_start: date,
    period_end: date,
) -> bool:
    """Check whether any active teacher in the school recorded a valid achievement in the period."""
    row = db.execute(
        text(
            """
            SELECT 1 AS found
            FROM achievements a
            INNER JOIN users u ON u.id = a.recorded_by
            WHERE a.school_id = :school_id
              AND (a.trash IS NULL OR a.trash = 0)
              AND u.school_id = :school_id
              AND u.role = 'teacher'
              AND (u.trash IS NULL OR u.trash = 0)
              AND a.date >= :period_start
              AND a.date <= :period_end
              AND TRIM(COALESCE(a.title, '')) <> ''
            LIMIT 1
            """
        ),
        {
            "school_id": school_id,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).first()
    return row is not None


def fetch_and_calculate_teacher_achievement_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
    school_has_activity: Optional[bool] = None,
) -> Dict[int, TeacherAchievementResult]:
    """Bulk-fetch teacher-attributed achievements (each counted once regardless of student count)."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    if school_has_activity is None:
        school_has_activity = school_has_teacher_achievement_activity(
            db, school_id, period_start, period_end
        )

    rows = db.execute(
        text(
            """
            SELECT
                a.id AS achievement_id,
                a.recorded_by,
                a.class_id,
                a.title,
                a.description,
                a.category,
                a.level,
                a.date AS achievement_date,
                a.awarding_body,
                a.createdAt AS created_at,
                COUNT(DISTINCT CASE WHEN (sa.trash IS NULL OR sa.trash = 0) THEN sa.id END) AS linked_student_count,
                COUNT(DISTINCT CASE
                    WHEN (sa.trash IS NULL OR sa.trash = 0)
                     AND (TRIM(COALESCE(sa.proof_document, '')) <> '' OR TRIM(COALESCE(sa.remarks, '')) <> '')
                    THEN sa.id
                END) AS proof_or_remarks_count
            FROM achievements a
            LEFT JOIN student_achievement sa ON sa.achievement_id = a.id
            WHERE a.school_id = :school_id
              AND a.recorded_by IN :teacher_ids
              AND (a.trash IS NULL OR a.trash = 0)
              AND a.date >= :period_start
              AND a.date <= :period_end
            GROUP BY
                a.id, a.recorded_by, a.class_id, a.title, a.description,
                a.category, a.level, a.date, a.awarding_body, a.createdAt
            ORDER BY a.recorded_by ASC, a.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_teacher[int(r["recorded_by"])].append(r)

    return {
        tid: calculate_teacher_achievement_score(
            achievement_rows=by_teacher.get(tid, ()),
            config=config,
            school_has_achievement_activity=school_has_activity,
        )
        for tid in teacher_ids
    }
