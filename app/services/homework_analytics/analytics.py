"""Five Independent Homework Intelligence Analytics Functions.

Implements:
1. calculate_homework_performance_trend(student_id, start_date, end_date, school_id)
2. detect_repeated_low_scores(student_id, start_date, end_date, school_id)
3. calculate_homework_consistency(student_id, start_date, end_date, school_id)
4. detect_sudden_learning_change(student_id, start_date, end_date, school_id)
5. analyze_homework_workload(student_id, start_date, end_date, school_id)

Design principles:
- Pure calculation logic is completely decoupled from SQL data collection.
- Each function can be invoked either with a live SQLAlchemy `db` Session (or default
  `SessionLocal`) OR with pre-fetched `records` for fast, isolated unit testing and
  single-query report aggregation.
- Uses `Asia/Kolkata` timezone for all current-date and calendar-week boundaries.
- Enforces strict Acadobs data accuracy rules:
  * `points = 0` or `NULL` means unmarked and is NEVER converted to a zero score.
  * Valid marked scores are `1..5`; normalized percentage is `(average_score / 5) * 100`.
  * `is_seen` is NEVER treated as homework completion.
  * Missing `solved_file` is NEVER treated as incomplete homework.
  * `updatedAt` is NEVER treated as a submission or marking timestamp.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config.homework_analytics_config import (
    HomeworkAnalyticsConfig,
    load_homework_analytics_config,
)
from app.services.homework_analytics.repository import fetch_student_homework_records


# ---------------------------------------------------------------------------
# Date & Timezone Helpers (Asia/Kolkata)
# ---------------------------------------------------------------------------


def get_ist_today(tz_name: str = "Asia/Kolkata") -> date:
    """Return the current calendar date in Asia/Kolkata (or configured timezone)."""
    return datetime.now(ZoneInfo(tz_name)).date()


def to_date(value: Any) -> Optional[date]:
    """Safely coerce a date, datetime, or ISO date string into a `datetime.date`."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def resolve_historical_period(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
    reference_today: Optional[date] = None,
) -> Tuple[date, date]:
    """
    Resolve the historical analysis period (default: last 60 calendar days ending today IST).
    Clamps default end_date to today; validates `start_date <= end_date` and max range.
    """
    cfg = config or load_homework_analytics_config()
    today = reference_today or get_ist_today(cfg.timezone)

    resolved_end = end_date or today
    if resolved_end > today:
        resolved_end = today

    if start_date is not None:
        resolved_start = start_date
    else:
        resolved_start = resolved_end - timedelta(days=cfg.historical_lookback_days - 1)

    if resolved_start > resolved_end:
        raise ValueError("start_date must be on or before end_date.")

    if (resolved_end - resolved_start).days + 1 > cfg.max_custom_range_days:
        raise ValueError(
            f"Requested date range exceeds maximum allowed window of {cfg.max_custom_range_days} days."
        )

    return resolved_start, resolved_end


def resolve_weekly_period(
    week_start: Optional[date] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
    reference_today: Optional[date] = None,
) -> Tuple[date, date]:
    """
    Resolve a Monday–Sunday calendar week in Asia/Kolkata.

    - If `week_start` is omitted, uses the current calendar week's Monday.
    - If `week_start` falls on a non-Monday day, normalizes to that week's Monday.
    - For the current week (or any week extending past today), `end_date` is clamped
      to `today` so future days and future homework are excluded from the weekly summary.
    """
    cfg = config or load_homework_analytics_config()
    today = reference_today or get_ist_today(cfg.timezone)

    anchor = week_start or today
    monday = anchor - timedelta(days=anchor.weekday())
    if monday > today:
        raise ValueError("week_start cannot be in the future.")

    sunday = monday + timedelta(days=6)
    end_date = min(sunday, today)
    return monday, end_date


# ---------------------------------------------------------------------------
# Record Normalization & Data Hygiene
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizedHomeworkRecord:
    """Clean, validated representation of one student homework assignment."""

    assignment_id: int
    homework_id: int
    student_id: int
    school_id: int
    subject_id: Optional[int]
    subject_name: str
    title: str
    due_date: Optional[date]
    effective_date: date
    homework_type: Optional[str]
    points_raw: Any
    score: Optional[float]  # Valid score in [min_valid_score, max_valid_score], else None
    is_marked: bool
    is_unmarked: bool
    is_invalid_score: bool
    remarks: Optional[str] = None

    def to_evidence_dict(self) -> Dict[str, Any]:
        """Compact, frontend-friendly evidence record."""
        return {
            "assignment_id": self.assignment_id,
            "homework_id": self.homework_id,
            "title": self.title,
            "subject_id": self.subject_id,
            "subject_name": self.subject_name,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "date": self.effective_date.isoformat(),
            "score": self.score,
            "score_percentage": round((self.score / 5.0) * 100.0, 2) if self.score is not None else None,
            "is_marked": self.is_marked,
            "homework_type": self.homework_type,
        }


def _parse_points(value: Any) -> Tuple[Optional[float], bool]:
    """Return (numeric_value, parse_ok)."""
    if value is None:
        return None, True
    if isinstance(value, str) and not value.strip():
        return None, True
    try:
        num = float(value)
        if num != num:  # NaN check
            return None, False
        return num, True
    except (TypeError, ValueError):
        return None, False


def normalize_homework_records(
    raw_rows: Sequence[Mapping[str, Any] | NormalizedHomeworkRecord],
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> List[NormalizedHomeworkRecord]:
    """
    Validate, deduplicate, and chronologically sort homework assignment rows.

    Handles:
    - Duplicate `homework_assignments` rows for the same `homework_id` (keeps highest `assignment_id`).
    - Null `due_date` (falls back to `homework_created_at` date; skips rows with no valid date at all).
    - `points = 0` or `NULL` -> unmarked (`is_unmarked=True`, `score=None`).
    - Out-of-range scores (`< 1` or `> 5`, excluding 0) -> flagged as `is_invalid_score=True`, excluded from averages.
    - Missing subject name -> `"Unspecified Subject"`.
    """
    cfg = config or load_homework_analytics_config()

    deduped: Dict[int, NormalizedHomeworkRecord] = {}
    for idx, item in enumerate(raw_rows):
        if isinstance(item, NormalizedHomeworkRecord):
            existing = deduped.get(item.homework_id)
            if existing is None or item.assignment_id >= existing.assignment_id:
                deduped[item.homework_id] = item
            continue

        hw_id_raw = item.get("homework_id")
        if hw_id_raw is None:
            continue
        try:
            hw_id = int(hw_id_raw)
        except (TypeError, ValueError):
            continue

        try:
            assignment_id = int(item.get("assignment_id") or item.get("id") or (idx + 1))
        except (TypeError, ValueError):
            assignment_id = idx + 1

        due_dt = to_date(item.get("due_date"))
        created_dt = to_date(item.get("homework_created_at") or item.get("createdAt"))
        # Effective date rationale:
        # Use `due_date` as primary chronological date because it reflects when the student
        # is expected to complete the homework; fall back to `homeworks.createdAt` only when
        # `due_date` is NULL.
        effective_dt = due_dt or created_dt
        if effective_dt is None:
            continue

        raw_pts = item.get("points")
        parsed_pts, parse_ok = _parse_points(raw_pts)

        if not parse_ok:
            score = None
            is_marked = False
            is_unmarked = False
            is_invalid = True
        elif parsed_pts is None or parsed_pts == 0:
            score = None
            is_marked = False
            is_unmarked = True
            is_invalid = False
        elif cfg.min_valid_score <= parsed_pts <= cfg.max_valid_score:
            score = round(parsed_pts, 2)
            is_marked = True
            is_unmarked = False
            is_invalid = False
        else:
            score = None
            is_marked = False
            is_unmarked = False
            is_invalid = True

        subject_id_raw = item.get("subject_id")
        try:
            subject_id = int(subject_id_raw) if subject_id_raw is not None else None
        except (TypeError, ValueError):
            subject_id = None

        subject_name = str(item.get("subject_name") or "").strip() or "Unspecified Subject"
        title = str(item.get("title") or "").strip() or f"Homework #{hw_id}"
        hw_type_raw = item.get("homework_type") or item.get("type")
        hw_type = str(hw_type_raw).strip().lower() if hw_type_raw else None
        remarks_raw = item.get("remarks")
        remarks = str(remarks_raw).strip() if remarks_raw else None

        try:
            student_id = int(item.get("student_id") or 0)
        except (TypeError, ValueError):
            student_id = 0
        try:
            school_id = int(item.get("school_id") or 0)
        except (TypeError, ValueError):
            school_id = 0

        rec = NormalizedHomeworkRecord(
            assignment_id=assignment_id,
            homework_id=hw_id,
            student_id=student_id,
            school_id=school_id,
            subject_id=subject_id,
            subject_name=subject_name,
            title=title,
            due_date=due_dt,
            effective_date=effective_dt,
            homework_type=hw_type,
            points_raw=raw_pts,
            score=score,
            is_marked=is_marked,
            is_unmarked=is_unmarked,
            is_invalid_score=is_invalid,
            remarks=remarks,
        )

        existing = deduped.get(hw_id)
        if existing is None or rec.assignment_id >= existing.assignment_id:
            deduped[hw_id] = rec

    return sorted(
        deduped.values(),
        key=lambda r: (r.effective_date, r.homework_id, r.assignment_id),
    )


def score_to_percentage(
    avg_score: Optional[float],
    max_score: int = 5,
) -> Optional[float]:
    """Normalize a 1–5 average score to a 0–100 percentage."""
    if avg_score is None or max_score <= 0:
        return None
    return round((avg_score / float(max_score)) * 100.0, 2)


def compute_average_score(records: Sequence[NormalizedHomeworkRecord]) -> Optional[float]:
    """Compute average score across marked records only; returns None when none are marked."""
    scores = [r.score for r in records if r.is_marked and r.score is not None]
    if not scores:
        return None
    return round(sum(scores) / len(scores), 2)


def compute_confidence(
    marked_count: int,
    total_count: int,
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> str:
    """Compute evidence-based confidence level: high, medium, low, or insufficient."""
    cfg = config or load_homework_analytics_config()
    if total_count <= 0 or marked_count <= 0:
        return "insufficient"

    coverage_pct = (marked_count / total_count) * 100.0
    if (
        marked_count >= cfg.confidence_high_min_marked
        and coverage_pct >= cfg.confidence_high_min_coverage_pct
    ):
        return "high"
    if (
        marked_count >= cfg.confidence_medium_min_marked
        and coverage_pct >= cfg.confidence_medium_min_coverage_pct
    ):
        return "medium"
    return "low"


def _load_records_if_needed(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    db: Optional[Session],
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]],
    config: HomeworkAnalyticsConfig,
) -> List[NormalizedHomeworkRecord]:
    """Return normalized records either from provided sequence or via repository SQL query."""
    if records is not None:
        normalized = normalize_homework_records(records, config)
        return [r for r in normalized if start_date <= r.effective_date <= end_date]

    if db is not None:
        raw = fetch_student_homework_records(db, student_id, school_id, start_date, end_date)
        return normalize_homework_records(raw, config)

    from app.database.connection import SessionLocal

    with SessionLocal() as session:
        raw = fetch_student_homework_records(session, student_id, school_id, start_date, end_date)
        return normalize_homework_records(raw, config)


def _filter_by_date(
    records: Sequence[NormalizedHomeworkRecord],
    start_date: date,
    end_date: date,
) -> List[NormalizedHomeworkRecord]:
    return [r for r in records if start_date <= r.effective_date <= end_date]


# ---------------------------------------------------------------------------
# Function 1: Homework Performance Trend
# ---------------------------------------------------------------------------


def calculate_homework_performance_trend(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    *,
    db: Optional[Session] = None,
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    baseline_records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    mode: str = "historical",
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> Dict[str, Any]:
    """
    Function 1 – Homework Performance Trend.

    Determines whether the student's homework performance is improving, declining,
    stable, or has insufficient data.

    - In `historical` mode: compares the latest 1 week (`trend_recent_window_days`, default 7 days)
      against the immediately preceding 1 month (`trend_previous_window_days`, default 30 days),
      while using the full [start_date, end_date] window as the broader baseline.
    - In `weekly` mode: compares the target week [start_date, end_date] against the
      immediately preceding 7-day week [start_date - 7d, start_date - 1d].
    """
    cfg = config or load_homework_analytics_config()

    period_records = _load_records_if_needed(
        student_id, start_date, end_date, school_id, db, records, cfg
    )

    if mode == "weekly":
        recent_start = start_date
        recent_end = end_date
        prev_start = start_date - timedelta(days=7)
        prev_end = start_date - timedelta(days=1)

        if baseline_records is not None:
            all_norm = normalize_homework_records(baseline_records, cfg)
            prev_records = _filter_by_date(all_norm, prev_start, prev_end)
            baseline_pool = all_norm
        else:
            prev_records = _load_records_if_needed(
                student_id, prev_start, prev_end, school_id, db, None, cfg
            )
            baseline_pool = period_records
        recent_records = period_records
    else:
        recent_win = cfg.trend_recent_window_days
        prev_win = cfg.trend_previous_window_days
        recent_end = end_date
        recent_start = max(start_date, end_date - timedelta(days=recent_win - 1))
        prev_end = recent_start - timedelta(days=1)
        prev_start = max(start_date, prev_end - timedelta(days=prev_win - 1))

        recent_records = _filter_by_date(period_records, recent_start, recent_end)
        prev_records = (
            _filter_by_date(period_records, prev_start, prev_end)
            if prev_start <= prev_end
            else []
        )
        baseline_pool = (
            normalize_homework_records(baseline_records, cfg)
            if baseline_records is not None
            else period_records
        )

    total_assignments = len(period_records)
    marked_records = [r for r in period_records if r.is_marked]
    unmarked_count = sum(1 for r in period_records if r.is_unmarked)
    invalid_count = sum(1 for r in period_records if r.is_invalid_score)
    marked_count = len(marked_records)

    avg_score = compute_average_score(period_records)
    avg_pct = score_to_percentage(avg_score, cfg.max_valid_score)

    recent_marked = [r for r in recent_records if r.is_marked]
    prev_marked = [r for r in prev_records if r.is_marked]

    recent_avg = compute_average_score(recent_marked)
    recent_pct = score_to_percentage(recent_avg, cfg.max_valid_score)
    prev_avg = compute_average_score(prev_marked)
    prev_pct = score_to_percentage(prev_avg, cfg.max_valid_score)

    baseline_avg = compute_average_score(baseline_pool)
    baseline_pct = score_to_percentage(baseline_avg, cfg.max_valid_score)

    score_change_points: Optional[float] = None
    score_change_pct: Optional[float] = None
    if recent_avg is not None and prev_avg is not None and recent_pct is not None and prev_pct is not None:
        score_change_points = round(recent_avg - prev_avg, 2)
        score_change_pct = round(recent_pct - prev_pct, 2)

    min_req = cfg.trend_min_marked_per_period
    if len(recent_marked) < min_req or len(prev_marked) < min_req or score_change_pct is None:
        status = "insufficient_data"
        direction = "insufficient_data"
    elif score_change_pct >= cfg.trend_change_threshold_pct:
        status = "improving"
        direction = "upward"
    elif score_change_pct <= -cfg.trend_change_threshold_pct:
        status = "declining"
        direction = "downward"
    else:
        status = "stable"
        direction = "stable"

    confidence = compute_confidence(marked_count, total_assignments, cfg)
    if status == "insufficient_data" and confidence == "high":
        confidence = "low"

    if status == "improving":
        parent_rec = (
            f"Homework performance has improved recently (up by {abs(score_change_pct):.1f} percentage points). "
            "Acknowledge your child's effort and encourage keeping up their regular study routine."
        )
        teacher_rec = (
            f"Recent marked homework average rose from {prev_avg}/5 to {recent_avg}/5 "
            f"(+{abs(score_change_pct):.1f} percentage points). Reinforce the strategies that are working well."
        )
    elif status == "declining":
        parent_rec = (
            f"Recent homework scores have decreased by {abs(score_change_pct):.1f} percentage points compared with the "
            "previous period. Have a supportive conversation with your child to see if any recent topics need extra review."
        )
        teacher_rec = (
            f"Marked homework average declined from {prev_avg}/5 to {recent_avg}/5 "
            f"(-{abs(score_change_pct):.1f} percentage points). Review recent topics and consider targeted guided practice."
        )
    elif status == "stable":
        parent_rec = (
            f"Homework performance has remained steady around {avg_score}/5 ({avg_pct}%). "
            "Continue supporting a calm, consistent homework routine at home."
        )
        teacher_rec = (
            f"Homework performance is stable (recent {recent_avg}/5 vs previous {prev_avg}/5). "
            "Maintain current instructional support and monitor for any subject-specific needs."
        )
    else:
        parent_rec = (
            "There are not yet enough marked homework assignments across both comparison periods to determine a reliable trend. "
            "More insights will appear once additional homework is marked."
        )
        teacher_rec = (
            f"Insufficient marked homework for trend comparison (need at least {min_req} marked items in both periods; "
            f"found {len(recent_marked)} recent and {len(prev_marked)} previous). Completing marking will improve trend visibility."
        )

    return {
        "status": status,
        "performance_direction": direction,
        "confidence": confidence,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": cfg.timezone,
        },
        "comparison_windows": {
            "mode": mode,
            "recent": {
                "start_date": recent_start.isoformat(),
                "end_date": recent_end.isoformat(),
                "marked_count": len(recent_marked),
            },
            "previous": {
                "start_date": prev_start.isoformat(),
                "end_date": prev_end.isoformat(),
                "marked_count": len(prev_marked),
            },
        },
        "total_homework_assignments": total_assignments,
        "marked_homework_count": marked_count,
        "unmarked_homework_count": unmarked_count,
        "invalid_score_count": invalid_count,
        "average_marked_score": avg_score,
        "average_score_percentage": avg_pct,
        "previous_period_average": prev_avg,
        "previous_period_percentage": prev_pct,
        "recent_period_average": recent_avg,
        "recent_period_percentage": recent_pct,
        "baseline_average": baseline_avg,
        "baseline_percentage": baseline_pct,
        "score_change": score_change_points,
        "score_change_percentage": score_change_pct,
        "parent_recommendation": parent_rec,
        "teacher_recommendation": teacher_rec,
        "supporting_records": [r.to_evidence_dict() for r in marked_records],
    }


# ---------------------------------------------------------------------------
# Function 2: Repeated Low Score Alert
# ---------------------------------------------------------------------------


def detect_repeated_low_scores(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    *,
    db: Optional[Session] = None,
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> Dict[str, Any]:
    """
    Function 2 – Repeated Low Score Alert.

    Identifies repeated difficulty with homework using scores of 1 or 2 out of 5.
    Chronologically orders marked homework only; unmarked homework NEVER breaks
    or creates a consecutive low-score sequence.
    """
    cfg = config or load_homework_analytics_config()

    period_records = _load_records_if_needed(
        student_id, start_date, end_date, school_id, db, records, cfg
    )

    # Filter strictly to marked records in chronological order so unmarked rows
    # never break or artificially create consecutive low-score streaks.
    marked_records = [r for r in period_records if r.is_marked and r.score is not None]
    total_marked = len(marked_records)
    low_records = [r for r in marked_records if r.score is not None and r.score <= cfg.low_score_max]
    low_count = len(low_records)
    low_pct = round((low_count / total_marked) * 100.0, 2) if total_marked > 0 else None

    # Consecutive low score streak calculation across marked sequence
    max_streak = 0
    max_streak_records: List[NormalizedHomeworkRecord] = []
    cur_streak_records: List[NormalizedHomeworkRecord] = []

    for rec in marked_records:
        if rec.score is not None and rec.score <= cfg.low_score_max:
            cur_streak_records.append(rec)
            if len(cur_streak_records) >= max_streak:
                max_streak = len(cur_streak_records)
                max_streak_records = list(cur_streak_records)
        else:
            cur_streak_records = []

    current_consecutive = len(cur_streak_records)

    # Subject-level grouping of low scores
    low_by_subject: Dict[str, List[NormalizedHomeworkRecord]] = defaultdict(list)
    for rec in low_records:
        low_by_subject[rec.subject_name].append(rec)

    subjects_with_repeated_low = [
        {
            "subject_name": subj,
            "low_score_count": len(recs),
            "average_low_score": compute_average_score(recs),
            "records": [r.to_evidence_dict() for r in recs],
        }
        for subj, recs in sorted(low_by_subject.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(recs) >= cfg.repeated_low_subject_threshold
    ]

    distinct_low_subjects = sorted(low_by_subject.keys())

    # Evaluate configurable alert rules
    triggered_rules: List[str] = []
    triggering_map: Dict[int, NormalizedHomeworkRecord] = {}

    if total_marked < cfg.repeated_low_min_marked and max_streak < cfg.repeated_low_consecutive_threshold:
        status = "insufficient_data"
    else:
        if max_streak >= cfg.repeated_low_consecutive_threshold:
            triggered_rules.append("consecutive_low_scores")
            for r in max_streak_records:
                triggering_map[r.homework_id] = r

        if subjects_with_repeated_low:
            triggered_rules.append("repeated_subject_low_scores")
            for subj_info in subjects_with_repeated_low:
                for r in low_by_subject[subj_info["subject_name"]]:
                    triggering_map[r.homework_id] = r

        if (
            len(distinct_low_subjects) >= cfg.repeated_low_multi_subject_min_subjects
            and low_count >= cfg.repeated_low_multi_subject_min_total
        ):
            triggered_rules.append("multi_subject_low_scores")
            for r in low_records:
                triggering_map[r.homework_id] = r

        if "consecutive_low_scores" in triggered_rules:
            status = "repeated_difficulty_alert"
        elif "multi_subject_low_scores" in triggered_rules:
            status = "broader_learning_support_suggested"
        elif "repeated_subject_low_scores" in triggered_rules:
            status = "subject_support_suggested"
        elif low_count > 0:
            status = "isolated_low_scores"
        else:
            status = "no_alert"

    triggering_records = [
        r.to_evidence_dict()
        for r in sorted(triggering_map.values(), key=lambda x: (x.effective_date, x.homework_id))
    ]
    confidence = compute_confidence(total_marked, len(period_records), cfg)

    if status == "repeated_difficulty_alert":
        parent_rec = (
            f"Your child received lower scores (1–2 out of 5) on {max_streak} consecutive marked homework assignments. "
            "A gentle check-in about which parts felt challenging and connecting with the teacher for extra guidance may help."
        )
        teacher_rec = (
            f"Student recorded {max_streak} consecutive marked low scores (1–2/5). "
            "Review the triggering assignments to check for conceptual gaps or pacing needs and offer scaffolded practice."
        )
    elif status == "broader_learning_support_suggested":
        subj_list = ", ".join(distinct_low_subjects[:4])
        parent_rec = (
            f"Lower homework scores appeared across multiple subjects ({subj_list}). "
            "Consider reviewing daily study routines together and speaking with the class teacher about general learning support."
        )
        teacher_rec = (
            f"Repeated low scores ({low_count} marked items) span multiple subjects ({subj_list}). "
            "Coordinate across subject teachers to check for shared skill gaps, attendance disruptions, or study-habit support."
        )
    elif status == "subject_support_suggested":
        subj_names = ", ".join(s["subject_name"] for s in subjects_with_repeated_low)
        parent_rec = (
            f"Additional practice may be helpful in {subj_names}, where several recent homework assignments received lower scores. "
            "Encourage step-by-step review and ask the subject teacher for practice resources."
        )
        teacher_rec = (
            f"Repeated low homework scores detected in {subj_names}. "
            "Targeted concept reinforcement or small-group review in these subjects is recommended."
        )
    elif status == "isolated_low_scores":
        parent_rec = (
            "A small number of homework assignments had lower scores, without a repeated pattern. "
            "Reviewing those specific exercises together can help clarify any isolated doubts."
        )
        teacher_rec = (
            f"{low_count} isolated low score(s) recorded out of {total_marked} marked assignments. "
            "No repeated difficulty pattern is currently indicated; continue normal monitoring."
        )
    elif status == "no_alert":
        parent_rec = "No repeated low homework scores were observed in this period."
        teacher_rec = "No repeated low-score pattern detected in marked homework during this period."
    else:
        parent_rec = "Not enough marked homework is available yet to check for repeated low-score patterns."
        teacher_rec = (
            f"Only {total_marked} marked assignment(s) available; at least {cfg.repeated_low_min_marked} marked items "
            "are needed to assess repeated low-score patterns."
        )

    return {
        "status": status,
        "confidence": confidence,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": cfg.timezone,
        },
        "total_marked_homework": total_marked,
        "low_score_count": low_count,
        "low_score_percentage": low_pct,
        "consecutive_low_score_count": max_streak,
        "current_consecutive_low_score_count": current_consecutive,
        "triggered_rules": triggered_rules,
        "subjects_with_repeated_low_scores": subjects_with_repeated_low,
        "triggering_records": triggering_records,
        "supporting_records": [r.to_evidence_dict() for r in low_records],
        "parent_recommendation": parent_rec,
        "teacher_recommendation": teacher_rec,
    }


# ---------------------------------------------------------------------------
# Function 3: Homework Consistency
# ---------------------------------------------------------------------------


def calculate_homework_consistency(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    *,
    db: Optional[Session] = None,
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> Dict[str, Any]:
    """
    Function 3 – Homework Consistency.

    Evaluates weekly homework activity, marking coverage, and gaps between marked
    homework records while clearly distinguishing student participation signals,
    teacher marking coverage, and missing/incomplete data.
    """
    cfg = config or load_homework_analytics_config()

    period_records = _load_records_if_needed(
        student_id, start_date, end_date, school_id, db, records, cfg
    )

    total_assigned = len(period_records)
    marked_records = [r for r in period_records if r.is_marked]
    unmarked_records = [r for r in period_records if r.is_unmarked]
    marked_count = len(marked_records)
    unmarked_count = len(unmarked_records)
    marking_coverage_pct = (
        round((marked_count / total_assigned) * 100.0, 2) if total_assigned > 0 else None
    )

    # Build Monday–Sunday weekly buckets covering [start_date, end_date]
    first_monday = start_date - timedelta(days=start_date.weekday())
    week_buckets: List[Tuple[date, date]] = []
    cur = first_monday
    while cur <= end_date:
        w_end = min(cur + timedelta(days=6), end_date)
        w_start = max(cur, start_date)
        week_buckets.append((w_start, w_end))
        cur += timedelta(days=7)

    weekly_activity: List[Dict[str, Any]] = []
    weeks_with_records = 0
    weeks_with_marked = 0
    weeks_without_marked = 0

    for w_start, w_end in week_buckets:
        w_recs = _filter_by_date(period_records, w_start, w_end)
        w_marked = [r for r in w_recs if r.is_marked]
        w_unmarked = [r for r in w_recs if r.is_unmarked]
        w_avg = compute_average_score(w_marked)

        if w_recs:
            weeks_with_records += 1
        if w_marked:
            weeks_with_marked += 1
        else:
            weeks_without_marked += 1

        weekly_activity.append(
            {
                "week_start": w_start.isoformat(),
                "week_end": w_end.isoformat(),
                "assigned_count": len(w_recs),
                "marked_count": len(w_marked),
                "unmarked_count": len(w_unmarked),
                "average_score": w_avg,
                "average_score_percentage": score_to_percentage(w_avg, cfg.max_valid_score),
            }
        )

    # Longest gap in days between consecutive marked homework effective dates
    marked_dates = sorted({r.effective_date for r in marked_records})
    longest_gap_days: Optional[int] = None
    if len(marked_dates) >= 2:
        longest_gap_days = max(
            (marked_dates[i] - marked_dates[i - 1]).days for i in range(1, len(marked_dates))
        )
    elif len(marked_dates) == 1:
        longest_gap_days = 0

    # Determine consistency status while separating teacher marking coverage from student consistency
    data_limitation_note: Optional[str] = None
    if total_assigned == 0:
        consistency_status = "insufficient_data"
        data_limitation_note = "No homework assignments were recorded for this student during the selected period."
    elif marked_count == 0 or (
        marking_coverage_pct is not None and marking_coverage_pct < cfg.consistency_low_coverage_pct
    ):
        consistency_status = "limited_by_marking_coverage"
        data_limitation_note = (
            f"Only {marked_count} of {total_assigned} assigned homework items ({marking_coverage_pct or 0:.1f}%) "
            "have been marked by teachers. Consistency insights are limited until more assignments are marked."
        )
    else:
        active_marked_ratio = (
            weeks_with_marked / weeks_with_records if weeks_with_records > 0 else 0.0
        )
        if (
            (longest_gap_days is None or longest_gap_days <= cfg.consistency_moderate_gap_days)
            and active_marked_ratio >= 0.75
            and (marking_coverage_pct or 0.0) >= cfg.consistency_high_coverage_pct
        ):
            consistency_status = "consistent"
        elif (
            (longest_gap_days is not None and longest_gap_days >= cfg.consistency_long_gap_days)
            or active_marked_ratio < 0.50
        ):
            consistency_status = "inconsistent"
        else:
            consistency_status = "moderately_consistent"

    confidence = compute_confidence(marked_count, total_assigned, cfg)
    if consistency_status == "limited_by_marking_coverage":
        confidence = "low" if marked_count > 0 else "insufficient"

    if consistency_status == "consistent":
        parent_rec = (
            "Your child has regular marked homework records across this period. "
            "Maintaining a predictable daily homework time will help sustain this steady rhythm."
        )
        teacher_rec = (
            f"Consistent marked homework activity ({marked_count}/{total_assigned} marked; "
            f"{marking_coverage_pct}% coverage). Continue regular feedback."
        )
    elif consistency_status == "moderately_consistent":
        parent_rec = (
            "Homework activity is generally steady, with a few quieter stretches or unmarked items. "
            "Checking the homework schedule regularly can help keep progress smooth."
        )
        teacher_rec = (
            f"Moderate consistency ({weeks_with_marked}/{weeks_with_records} homework weeks have marked items; "
            f"longest gap {longest_gap_days} days). Confirm whether gaps reflect absences or pending marking."
        )
    elif consistency_status == "inconsistent":
        parent_rec = (
            "There were noticeable gaps between marked homework records in this period. "
            "Checking in with your child and the teacher can clarify whether assignments were missed or are still awaiting marking."
        )
        teacher_rec = (
            f"Irregular marked homework intervals (longest gap: {longest_gap_days} days; "
            f"{weeks_without_marked} week(s) without marked homework). Verify submission follow-up and marking status."
        )
    elif consistency_status == "limited_by_marking_coverage":
        parent_rec = (
            "Many homework assignments in this period are still unmarked by teachers, so consistency cannot be reliably assessed yet."
        )
        teacher_rec = (
            f"Marking coverage is low ({marked_count}/{total_assigned} marked, {marking_coverage_pct}%). "
            "Updating homework points will make student consistency tracking accurate."
        )
    else:
        parent_rec = "No homework records were found in this period to evaluate consistency."
        teacher_rec = "No homework assignments found in this period."

    return {
        "consistency_status": consistency_status,
        "status": consistency_status,
        "confidence": confidence,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": cfg.timezone,
        },
        "total_assigned": total_assigned,
        "marked_assignments": marked_count,
        "unmarked_assignments": unmarked_count,
        "marking_coverage_percentage": marking_coverage_pct,
        "weeks_with_homework_records": weeks_with_records,
        "weeks_with_marked_homework": weeks_with_marked,
        "weeks_with_no_marked_homework": weeks_without_marked,
        "longest_gap_days": longest_gap_days,
        "weekly_activity": weekly_activity,
        "data_quality_distinction": {
            "teacher_marking_coverage": (
                "high"
                if (marking_coverage_pct or 0.0) >= cfg.consistency_high_coverage_pct
                else "moderate"
                if (marking_coverage_pct or 0.0) >= cfg.consistency_low_coverage_pct
                else "low"
            ),
            "student_participation_note": (
                "Evaluated only from teacher-marked homework records; missing solved_file and is_seen "
                "are not used as proof of non-completion or completion."
            ),
            "data_limitation_note": data_limitation_note,
        },
        "supporting_records": [r.to_evidence_dict() for r in period_records],
        "recommendation": parent_rec,
        "parent_recommendation": parent_rec,
        "teacher_recommendation": teacher_rec,
    }


# ---------------------------------------------------------------------------
# Function 4: Sudden Learning Change
# ---------------------------------------------------------------------------


def detect_sudden_learning_change(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    *,
    db: Optional[Session] = None,
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    baseline_records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> Dict[str, Any]:
    """
    Function 4 – Sudden Learning Change.

    Compares the latest 7 days against the previous 7 days and the student's
    60-day personal baseline to detect noticeable short-term shifts without
    making diagnostic or alarming claims.
    """
    cfg = config or load_homework_analytics_config()

    win = cfg.sudden_change_window_days
    recent_end = end_date
    recent_start = end_date - timedelta(days=win - 1)
    prev_end = recent_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=win - 1)
    baseline_start = min(start_date, end_date - timedelta(days=cfg.historical_lookback_days - 1))

    if baseline_records is not None:
        all_norm = normalize_homework_records(baseline_records, cfg)
    elif records is not None:
        all_norm = normalize_homework_records(records, cfg)
    else:
        all_norm = _load_records_if_needed(
            student_id, baseline_start, end_date, school_id, db, None, cfg
        )

    recent_recs = _filter_by_date(all_norm, recent_start, recent_end)
    prev_recs = _filter_by_date(all_norm, prev_start, prev_end)
    baseline_recs = _filter_by_date(all_norm, baseline_start, end_date)

    recent_marked = [r for r in recent_recs if r.is_marked]
    prev_marked = [r for r in prev_recs if r.is_marked]
    baseline_marked = [r for r in baseline_recs if r.is_marked]

    recent_avg = compute_average_score(recent_marked)
    recent_pct = score_to_percentage(recent_avg, cfg.max_valid_score)
    prev_avg = compute_average_score(prev_marked)
    prev_pct = score_to_percentage(prev_avg, cfg.max_valid_score)
    baseline_avg = compute_average_score(baseline_marked)
    baseline_pct = score_to_percentage(baseline_avg, cfg.max_valid_score)

    score_change_points: Optional[float] = None
    score_change_pct: Optional[float] = None
    if recent_avg is not None and prev_avg is not None and recent_pct is not None and prev_pct is not None:
        score_change_points = round(recent_avg - prev_avg, 2)
        score_change_pct = round(recent_pct - prev_pct, 2)

    baseline_diff_pct: Optional[float] = None
    if recent_pct is not None and baseline_pct is not None:
        baseline_diff_pct = round(recent_pct - baseline_pct, 2)

    min_req = cfg.sudden_change_min_marked_per_period
    if len(recent_marked) < min_req or len(prev_marked) < min_req or score_change_pct is None:
        status = "insufficient_data"
        change_direction = "insufficient_data"
        change_magnitude = None
    elif score_change_pct <= -cfg.sudden_change_threshold_pct:
        status = "significant_decline"
        change_direction = "decline"
        change_magnitude = round(abs(score_change_pct), 2)
    elif score_change_pct >= cfg.sudden_change_threshold_pct:
        status = "significant_improvement"
        change_direction = "improvement"
        change_magnitude = round(abs(score_change_pct), 2)
    else:
        status = "stable"
        change_direction = "stable"
        change_magnitude = round(abs(score_change_pct), 2)

    combined_total = len(recent_recs) + len(prev_recs)
    combined_marked = len(recent_marked) + len(prev_marked)
    confidence = compute_confidence(combined_marked, combined_total, cfg)
    if status == "insufficient_data":
        confidence = "insufficient" if combined_marked == 0 else "low"

    if status == "significant_decline":
        parent_rec = (
            "Recent homework performance has decreased compared with the student's usual pattern. "
            "A supportive conversation may help identify whether the student is finding the work difficult "
            "or needs additional support."
        )
        teacher_rec = (
            f"7-day marked homework average dropped from {prev_avg}/5 to {recent_avg}/5 "
            f"(-{change_magnitude:.1f} percentage points; 60-day baseline {baseline_avg}/5). "
            "A supportive check-in can help identify missed lessons, topic difficulty, or schedule pressure."
        )
    elif status == "significant_improvement":
        parent_rec = (
            f"Recent homework performance increased notably (+{change_magnitude:.1f} percentage points compared with the "
            "previous week). Celebrate this positive progress and encourage the habits supporting it."
        )
        teacher_rec = (
            f"7-day marked average rose from {prev_avg}/5 to {recent_avg}/5 "
            f"(+{change_magnitude:.1f} percentage points). Acknowledge the improvement with the student."
        )
    elif status == "stable":
        parent_rec = (
            "Recent homework scores are consistent with the student's previous week and usual baseline."
        )
        teacher_rec = (
            f"No sudden change detected (recent 7-day average {recent_avg}/5 vs previous 7-day {prev_avg}/5; "
            f"baseline {baseline_avg}/5)."
        )
    else:
        parent_rec = (
            "There are not enough marked homework records in the latest and previous 7-day windows to evaluate sudden changes."
        )
        teacher_rec = (
            f"Insufficient marked homework for 7-day comparison (need at least {min_req} marked items in each 7-day window; "
            f"found {len(recent_marked)} recent and {len(prev_marked)} previous)."
        )

    return {
        "status": status,
        "confidence": confidence,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": cfg.timezone,
        },
        "comparison_windows": {
            "recent_7_days": {
                "start_date": recent_start.isoformat(),
                "end_date": recent_end.isoformat(),
                "marked_count": len(recent_marked),
            },
            "previous_7_days": {
                "start_date": prev_start.isoformat(),
                "end_date": prev_end.isoformat(),
                "marked_count": len(prev_marked),
            },
            "baseline_60_days": {
                "start_date": baseline_start.isoformat(),
                "end_date": end_date.isoformat(),
                "marked_count": len(baseline_marked),
            },
        },
        "recent_average_score": recent_avg,
        "recent_average_percentage": recent_pct,
        "previous_average_score": prev_avg,
        "previous_average_percentage": prev_pct,
        "baseline_average_score": baseline_avg,
        "baseline_average_percentage": baseline_pct,
        "score_change": score_change_points,
        "score_change_percentage": score_change_pct,
        "baseline_change_percentage": baseline_diff_pct,
        "recent_marked_homework_count": len(recent_marked),
        "previous_marked_homework_count": len(prev_marked),
        "change_direction": change_direction,
        "change_magnitude": change_magnitude,
        "supporting_records": {
            "recent": [r.to_evidence_dict() for r in recent_marked],
            "previous": [r.to_evidence_dict() for r in prev_marked],
        },
        "parent_recommendation": parent_rec,
        "teacher_recommendation": teacher_rec,
    }


# ---------------------------------------------------------------------------
# Function 5: Homework Workload & Overload Signal
# ---------------------------------------------------------------------------


def analyze_homework_workload(
    student_id: int,
    start_date: date,
    end_date: date,
    school_id: int,
    *,
    db: Optional[Session] = None,
    records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    baseline_records: Optional[Sequence[Mapping[str, Any] | NormalizedHomeworkRecord]] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
) -> Dict[str, Any]:
    """
    Function 5 – Homework Workload & Overload Signal.

    Uses `homeworks.due_date` strictly where valid to identify clustered homework
    deadlines. Declares a `possible_workload_concern` ONLY when all three signals
    occur together:
      1. Workload is noticeably higher than the student's own historical average.
      2. Several assignments are due close together (multi-assignment days or 3-day cluster).
      3. Homework performance also decreases during that high-workload period.
    """
    cfg = config or load_homework_analytics_config()

    period_records = _load_records_if_needed(
        student_id, start_date, end_date, school_id, db, records, cfg
    )

    # Strictly use valid `due_date` for workload period calculations
    due_records = [r for r in period_records if r.due_date is not None]
    missing_due_date_count = len(period_records) - len(due_records)

    # Historical baseline records (60 days ending on end_date) for personal workload comparison
    baseline_start = min(start_date, end_date - timedelta(days=cfg.historical_lookback_days - 1))
    if baseline_records is not None:
        baseline_all = normalize_homework_records(baseline_records, cfg)
    elif records is not None:
        baseline_all = normalize_homework_records(records, cfg)
    else:
        baseline_all = _load_records_if_needed(
            student_id, baseline_start, end_date, school_id, db, None, cfg
        )
    baseline_due = [
        r for r in baseline_all if r.due_date is not None and baseline_start <= r.due_date <= end_date
    ]

    # Daily workload aggregation
    by_day: Dict[date, List[NormalizedHomeworkRecord]] = defaultdict(list)
    for rec in due_records:
        if rec.due_date is not None:
            by_day[rec.due_date].append(rec)

    daily_workload: List[Dict[str, Any]] = []
    for d in sorted(by_day.keys()):
        day_recs = by_day[d]
        day_avg = compute_average_score(day_recs)
        daily_workload.append(
            {
                "date": d.isoformat(),
                "assignments_due": len(day_recs),
                "marked_count": sum(1 for r in day_recs if r.is_marked),
                "average_score": day_avg,
                "average_score_percentage": score_to_percentage(day_avg, cfg.max_valid_score),
                "subjects": sorted({r.subject_name for r in day_recs}),
                "titles": [r.title for r in day_recs],
            }
        )

    assignments_due = len(due_records)
    max_per_day = max((len(v) for v in by_day.values()), default=0)
    days_with_multiple = sum(
        1 for v in by_day.values() if len(v) >= cfg.workload_multi_assignment_day_threshold
    )

    # Weekly workload aggregation
    by_week: Dict[date, List[NormalizedHomeworkRecord]] = defaultdict(list)
    for rec in due_records:
        if rec.due_date is not None:
            w_mon = rec.due_date - timedelta(days=rec.due_date.weekday())
            by_week[w_mon].append(rec)

    period_days = max(1, (end_date - start_date).days + 1)
    period_weeks = max(1.0, period_days / 7.0)
    avg_per_week = round(assignments_due / period_weeks, 2)

    weekly_workload: List[Dict[str, Any]] = []
    for w_mon in sorted(by_week.keys()):
        w_recs = by_week[w_mon]
        w_avg = compute_average_score(w_recs)
        weekly_workload.append(
            {
                "week_start": w_mon.isoformat(),
                "week_end": min(w_mon + timedelta(days=6), end_date).isoformat(),
                "assignments_due": len(w_recs),
                "marked_count": sum(1 for r in w_recs if r.is_marked),
                "average_score": w_avg,
                "average_score_percentage": score_to_percentage(w_avg, cfg.max_valid_score),
            }
        )

    # Peak 3-consecutive-day cluster
    max_3day_count = 0
    peak_3day_window: Optional[Dict[str, Any]] = None
    peak_3day_dates: set[date] = set()
    sorted_days = sorted(by_day.keys())

    for anchor_day in sorted_days:
        w_end = anchor_day + timedelta(days=2)
        cluster_recs = [
            r
            for d_key in sorted_days
            if anchor_day <= d_key <= w_end
            for r in by_day[d_key]
        ]
        if len(cluster_recs) > max_3day_count:
            max_3day_count = len(cluster_recs)
            peak_3day_dates = {
                d_key for d_key in sorted_days if anchor_day <= d_key <= w_end
            }
            peak_3day_window = {
                "start_date": anchor_day.isoformat(),
                "end_date": w_end.isoformat(),
                "assignments_due": len(cluster_recs),
            }

    # Historical personal workload baseline comparison
    baseline_days = max(1, (end_date - baseline_start).days + 1)
    baseline_weeks = max(1.0, baseline_days / 7.0)
    historical_avg_per_week = round(len(baseline_due) / baseline_weeks, 2)

    # Compare peak weekly workload (for multi-week historical range) or current period weekly rate
    if period_days <= 7:
        compared_weekly_rate = float(assignments_due)
    else:
        compared_weekly_rate = float(max((len(v) for v in by_week.values()), default=0))

    workload_change_pct: Optional[float] = None
    if historical_avg_per_week > 0:
        workload_change_pct = round(
            ((compared_weekly_rate - historical_avg_per_week) / historical_avg_per_week) * 100.0,
            2,
        )

    # Identify high-workload dates (multi-assignment days or part of a heavy 3-day cluster)
    high_workload_dates: set[date] = {
        d for d, recs in by_day.items() if len(recs) >= cfg.workload_multi_assignment_day_threshold
    }
    if max_3day_count >= cfg.workload_3day_cluster_threshold:
        high_workload_dates.update(peak_3day_dates)

    high_workload_recs = [
        r for r in due_records if r.due_date is not None and r.due_date in high_workload_dates
    ]
    normal_workload_recs = [
        r for r in baseline_due if r.due_date is not None and r.due_date not in high_workload_dates
    ]

    high_wl_marked = [r for r in high_workload_recs if r.is_marked]
    normal_wl_marked = [r for r in normal_workload_recs if r.is_marked]

    high_wl_avg = compute_average_score(high_wl_marked)
    high_wl_pct = score_to_percentage(high_wl_avg, cfg.max_valid_score)
    # Compare high-workload scores against normal-workload baseline (or overall baseline if all days were high)
    reference_marked = normal_wl_marked if normal_wl_marked else [r for r in baseline_due if r.is_marked]
    reference_avg = compute_average_score(reference_marked)
    reference_pct = score_to_percentage(reference_avg, cfg.max_valid_score)

    perf_diff_pct: Optional[float] = None
    if high_wl_pct is not None and reference_pct is not None:
        perf_diff_pct = round(high_wl_pct - reference_pct, 2)

    # Three-part overload signal evaluation
    signal_higher_than_usual = (
        workload_change_pct is not None
        and workload_change_pct >= cfg.workload_increase_threshold_pct
    )
    signal_clustered_due_dates = (
        max_3day_count >= cfg.workload_3day_cluster_threshold
        or days_with_multiple >= 2
        or max_per_day >= 3
    )
    signal_performance_decreased = (
        len(high_wl_marked) >= cfg.workload_min_marked_for_drop
        and perf_diff_pct is not None
        and perf_diff_pct <= -cfg.workload_performance_drop_pct
    )

    if assignments_due == 0:
        workload_status = "insufficient_data"
    elif signal_higher_than_usual and signal_clustered_due_dates and signal_performance_decreased:
        workload_status = "possible_workload_concern"
    elif signal_higher_than_usual and signal_clustered_due_dates:
        workload_status = "elevated_workload_stable_performance"
    else:
        workload_status = "normal"

    marked_due_count = sum(1 for r in due_records if r.is_marked)
    confidence = compute_confidence(marked_due_count, assignments_due, cfg)

    if workload_status == "possible_workload_concern":
        teacher_rec = (
            "Several homework assignments were scheduled close together, and homework scores decreased "
            "during this period. Teachers may review the workload and coordinate due dates."
        )
        parent_rec = (
            "Several homework assignments were due close together during this period, and scores dipped slightly. "
            "Helping your child plan homework across the week and checking in with teachers on upcoming due dates may help."
        )
    elif workload_status == "elevated_workload_stable_performance":
        teacher_rec = (
            "Homework volume was higher than the student's usual weekly average with clustered due dates, "
            "though marked scores remained steady. Coordinating due dates across subjects can help keep workload balanced."
        )
        parent_rec = (
            "This period had more homework due close together than usual, and your child managed it steadily. "
            "Breaking larger tasks into smaller daily steps can keep busy weeks manageable."
        )
    elif workload_status == "normal":
        teacher_rec = "Homework due-date spacing and volume appear balanced relative to the student's usual schedule."
        parent_rec = "The homework schedule looks balanced during this period."
    else:
        teacher_rec = "No homework records with valid due dates were found in this period to assess workload."
        parent_rec = "No homework due-date records were available in this period."

    return {
        "workload_status": workload_status,
        "status": workload_status,
        "confidence": confidence,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": cfg.timezone,
        },
        "assignments_due": assignments_due,
        "missing_due_date_count": missing_due_date_count,
        "max_assignments_due_on_one_day": max_per_day,
        "average_assignments_per_week": avg_per_week,
        "historical_average_assignments_per_week": historical_avg_per_week,
        "workload_change_percentage": workload_change_pct,
        "days_with_multiple_assignments": days_with_multiple,
        "max_assignments_in_3_consecutive_days": max_3day_count,
        "peak_3_day_window": peak_3day_window,
        "daily_workload": daily_workload,
        "weekly_workload": weekly_workload,
        "overload_signals": {
            "higher_than_historical_average": signal_higher_than_usual,
            "clustered_due_dates": signal_clustered_due_dates,
            "performance_decreased_during_period": signal_performance_decreased,
        },
        "performance_during_workload": {
            "high_workload_marked_count": len(high_wl_marked),
            "high_workload_average_score": high_wl_avg,
            "high_workload_average_percentage": high_wl_pct,
            "baseline_reference_average_score": reference_avg,
            "baseline_reference_average_percentage": reference_pct,
            "score_difference_percentage": perf_diff_pct,
        },
        "supporting_records": [r.to_evidence_dict() for r in high_workload_recs or due_records],
        "recommendation": teacher_rec,
        "parent_recommendation": parent_rec,
        "teacher_recommendation": teacher_rec,
    }
