"""Report Aggregation Services for Homework Intelligence Analytics.

Provides:
1. generate_weekly_homework_report(student_id, week_start, school_id)
2. generate_historical_homework_report(student_id, start_date, end_date, school_id)
3. generate_teacher_homework_view(student_id, start_date, end_date, school_id)

All aggregators fetch the required baseline window in a single SQL query via the
repository layer, then pass normalized records into the five independent analytical
functions to avoid redundant database round-trips while keeping calculations pure.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

from sqlalchemy.orm import Session

from app.config.homework_analytics_config import (
    HomeworkAnalyticsConfig,
    load_homework_analytics_config,
)
from app.services.homework_analytics.analytics import (
    NormalizedHomeworkRecord,
    analyze_homework_workload,
    calculate_homework_consistency,
    calculate_homework_performance_trend,
    compute_average_score,
    compute_confidence,
    detect_repeated_low_scores,
    detect_sudden_learning_change,
    normalize_homework_records,
    resolve_historical_period,
    resolve_weekly_period,
    score_to_percentage,
)
from app.services.homework_analytics.repository import (
    fetch_class_homework_averages,
    fetch_student_homework_records,
    fetch_student_identity,
)


def _build_data_quality(
    records: Sequence[NormalizedHomeworkRecord],
    config: HomeworkAnalyticsConfig,
) -> Dict[str, Any]:
    total = len(records)
    marked = sum(1 for r in records if r.is_marked)
    unmarked = sum(1 for r in records if r.is_unmarked)
    invalid = sum(1 for r in records if r.is_invalid_score)
    coverage_pct = round((marked / total) * 100.0, 2) if total > 0 else 0.0
    confidence = compute_confidence(marked, total, config)
    return {
        "total_assignments": total,
        "marked_assignments": marked,
        "unmarked_assignments": unmarked,
        "invalid_score_assignments": invalid,
        "marking_coverage_percentage": coverage_pct,
        "confidence": confidence,
    }


def _build_subject_performance(
    period_records: Sequence[NormalizedHomeworkRecord],
    baseline_records: Sequence[NormalizedHomeworkRecord],
    config: HomeworkAnalyticsConfig,
    class_averages: Optional[Mapping[int, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Aggregate subject-wise homework performance with optional baseline and class comparison."""
    by_subject: Dict[str, List[NormalizedHomeworkRecord]] = defaultdict(list)
    for rec in period_records:
        by_subject[rec.subject_name].append(rec)

    baseline_by_subject: Dict[str, List[NormalizedHomeworkRecord]] = defaultdict(list)
    for rec in baseline_records:
        baseline_by_subject[rec.subject_name].append(rec)

    subjects_summary: List[Dict[str, Any]] = []
    for subj_name in sorted(by_subject.keys()):
        recs = by_subject[subj_name]
        marked = [r for r in recs if r.is_marked]
        unmarked = [r for r in recs if r.is_unmarked]
        avg_score = compute_average_score(marked)
        avg_pct = score_to_percentage(avg_score, config.max_valid_score)
        low_count = sum(
            1 for r in marked if r.score is not None and r.score <= config.low_score_max
        )

        base_avg = compute_average_score(baseline_by_subject.get(subj_name, ()))
        base_pct = score_to_percentage(base_avg, config.max_valid_score)
        diff_pct = (
            round(avg_pct - base_pct, 2)
            if avg_pct is not None and base_pct is not None
            else None
        )

        entry: Dict[str, Any] = {
            "subject_name": subj_name,
            "total_assignments": len(recs),
            "marked_assignments": len(marked),
            "unmarked_assignments": len(unmarked),
            "average_score": avg_score,
            "average_score_percentage": avg_pct,
            "low_score_count": low_count,
            "baseline_average_score": base_avg,
            "baseline_difference_percentage": diff_pct,
        }

        if class_averages is not None:
            class_scores = [
                class_averages[r.homework_id]["class_average_score"]
                for r in recs
                if r.homework_id in class_averages
                and class_averages[r.homework_id].get("class_average_score") is not None
            ]
            class_avg = round(sum(class_scores) / len(class_scores), 2) if class_scores else None
            entry["class_average_score"] = class_avg
            entry["class_average_percentage"] = score_to_percentage(
                class_avg, config.max_valid_score
            )

        subjects_summary.append(entry)

    return subjects_summary


def _compose_summary(
    *,
    period_label: str,
    data_quality: Mapping[str, Any],
    subject_performance: Sequence[Mapping[str, Any]],
    trend: Mapping[str, Any],
    low_scores: Mapping[str, Any],
    consistency: Mapping[str, Any],
    sudden_change: Mapping[str, Any],
    workload: Mapping[str, Any],
) -> Dict[str, Any]:
    """Build supportive, parent-friendly and teacher-friendly summary signals."""
    positive_progress: List[str] = []
    areas_for_support: List[str] = []

    avg_score = trend.get("average_marked_score")
    unmarked = int(data_quality.get("unmarked_assignments") or 0)
    marked = int(data_quality.get("marked_assignments") or 0)

    # Positive highlights
    if trend.get("status") == "improving":
        positive_progress.append(
            f"Homework scores improved by {abs(trend.get('score_change_percentage') or 0):.1f} percentage points compared with the previous period."
        )
    if sudden_change.get("status") == "significant_improvement":
        positive_progress.append("Noticeable recent improvement in marked homework scores.")
    if consistency.get("consistency_status") == "consistent":
        positive_progress.append("Steady homework participation with regular marked records.")

    strong_subjects = [
        s["subject_name"]
        for s in subject_performance
        if s.get("average_score") is not None and s["average_score"] >= 4.0
    ]
    if strong_subjects:
        positive_progress.append(
            f"Strong homework performance in {', '.join(strong_subjects[:3])}."
        )

    # Areas for support (non-diagnostic, non-punitive)
    if trend.get("status") == "declining":
        areas_for_support.append("Overall homework scores decreased compared with the previous period.")
    if sudden_change.get("status") == "significant_decline":
        areas_for_support.append("Recent 7-day homework scores dipped below the student's usual pattern.")
    if low_scores.get("status") in (
        "repeated_difficulty_alert",
        "subject_support_suggested",
        "broader_learning_support_suggested",
    ):
        subj_names = [
            s["subject_name"] for s in low_scores.get("subjects_with_repeated_low_scores", [])
        ]
        if subj_names:
            areas_for_support.append(
                f"Additional practice may help in {', '.join(subj_names[:3])}."
            )
        else:
            areas_for_support.append("Several recent homework assignments received lower scores (1–2 out of 5).")
    if workload.get("workload_status") == "possible_workload_concern":
        areas_for_support.append(
            "Multiple homework assignments were due close together while scores decreased."
        )
    if consistency.get("consistency_status") == "inconsistent":
        areas_for_support.append("There were noticeable gaps between marked homework records.")
    elif consistency.get("consistency_status") == "limited_by_marking_coverage":
        areas_for_support.append(
            "Many assignments are still unmarked by teachers, so current insights are partial."
        )

    # Overall status
    concerning_signals = sum(
        [
            trend.get("status") == "declining",
            sudden_change.get("status") == "significant_decline",
            low_scores.get("status")
            in (
                "repeated_difficulty_alert",
                "subject_support_suggested",
                "broader_learning_support_suggested",
            ),
            workload.get("workload_status") == "possible_workload_concern",
        ]
    )
    if marked == 0:
        overall_status = "insufficient_data"
    elif concerning_signals >= 2:
        overall_status = "needs_support"
    elif concerning_signals == 1:
        overall_status = "watch"
    elif trend.get("status") == "improving" or sudden_change.get("status") == "significant_improvement":
        overall_status = "improving"
    else:
        overall_status = "stable"

    teacher_checkin_suggested = concerning_signals >= 1

    # Parent-friendly narrative summary
    if marked == 0:
        parent_summary = (
            f"No marked homework scores were recorded for this {period_label} yet. "
            "Once teachers mark assigned homework, a fuller performance overview will appear."
        )
        parent_recommendation = (
            "Check in with your child on upcoming homework and wait for teacher marking updates."
        )
    elif concerning_signals >= 1:
        parent_summary = (
            f"Your child averaged {avg_score} out of 5 across {marked} marked homework assignment(s) this {period_label}. "
            "Homework scores have decreased compared with the previous period or show repeated lower scores. "
            "This may be related to missed lessons, difficulty understanding a topic, or a busy homework schedule."
        )
        if unmarked > 0:
            parent_summary += (
                f" Note that {unmarked} homework assignment(s) remain unmarked by the teacher, "
                "so the overall picture may update once marking is completed."
            )
        parent_recommendation = (
            "Please have a gentle conversation with your child about which topics felt challenging "
            "and contact the teacher if additional support is needed."
        )
    else:
        parent_summary = (
            f"Your child completed a {period_label} of homework with an average score of {avg_score} out of 5 "
            f"across {marked} marked assignment(s)."
        )
        if strong_subjects:
            parent_summary += f" Performance was strong in {', '.join(strong_subjects[:2])}."
        if unmarked > 0:
            parent_summary += (
                f" {unmarked} homework assignment(s) remain unmarked by the teacher, "
                "so the overall report may change when marking is completed."
            )
        parent_recommendation = (
            "Encourage your child's steady effort and maintain a calm, regular homework routine at home."
        )

    # Teacher-friendly summary recommendation
    if concerning_signals >= 1:
        teacher_parts = []
        if low_scores.get("status") in (
            "repeated_difficulty_alert",
            "subject_support_suggested",
            "broader_learning_support_suggested",
        ):
            teacher_parts.append(str(low_scores.get("teacher_recommendation") or ""))
        if workload.get("workload_status") == "possible_workload_concern":
            teacher_parts.append(str(workload.get("teacher_recommendation") or ""))
        if sudden_change.get("status") == "significant_decline":
            teacher_parts.append(str(sudden_change.get("teacher_recommendation") or ""))
        if not teacher_parts:
            teacher_parts.append(str(trend.get("teacher_recommendation") or ""))
        teacher_recommendation = " ".join(p for p in teacher_parts if p).strip()
    elif unmarked > 0 and (data_quality.get("marking_coverage_percentage") or 0) < 50:
        teacher_recommendation = (
            f"Complete marking for the {unmarked} unmarked assignment(s) to improve insight confidence."
        )
    else:
        teacher_recommendation = (
            "Student homework progress is steady. Continue regular feedback and timely marking."
        )

    return {
        "status": overall_status,
        "positive_progress": positive_progress,
        "areas_for_support": areas_for_support,
        "parent_summary": parent_summary,
        "parent_recommendation": parent_recommendation,
        "teacher_recommendation": teacher_recommendation,
        "teacher_checkin_suggested": teacher_checkin_suggested,
    }


def _fetch_context_and_records(
    student_id: int,
    school_id: int,
    baseline_start: date,
    end_date: date,
    db: Optional[Session],
    config: HomeworkAnalyticsConfig,
) -> tuple[Optional[Dict[str, Any]], List[NormalizedHomeworkRecord]]:
    if db is not None:
        student = fetch_student_identity(db, student_id, school_id)
        raw_rows = fetch_student_homework_records(db, student_id, school_id, baseline_start, end_date)
        return student, normalize_homework_records(raw_rows, config)

    from app.database.connection import SessionLocal

    with SessionLocal() as session:
        student = fetch_student_identity(session, student_id, school_id)
        raw_rows = fetch_student_homework_records(
            session, student_id, school_id, baseline_start, end_date
        )
        return student, normalize_homework_records(raw_rows, config)


# ---------------------------------------------------------------------------
# Weekly Parent Performance Report
# ---------------------------------------------------------------------------


def generate_weekly_homework_report(
    student_id: int,
    week_start: Optional[date],
    school_id: int,
    *,
    db: Optional[Session] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
    reference_today: Optional[date] = None,
    custom_end_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Generate the Weekly Parent Performance Report.

    Calls all five analytical functions for the requested calendar week (Monday–Sunday,
    clamped to today in Asia/Kolkata for the current week) while supplying the 60-day
    baseline for previous-week and personal-baseline comparisons.
    """
    cfg = config or load_homework_analytics_config()
    resolved_start, resolved_end = resolve_weekly_period(
        week_start=week_start,
        config=cfg,
        reference_today=reference_today,
    )
    if custom_end_date is not None:
        if custom_end_date < resolved_start:
            raise ValueError("end_date must be on or after start_date.")
        resolved_end = min(custom_end_date, resolved_end)

    baseline_start = resolved_end - timedelta(days=cfg.historical_lookback_days - 1)
    student, baseline_records = _fetch_context_and_records(
        student_id=student_id,
        school_id=school_id,
        baseline_start=baseline_start,
        end_date=resolved_end,
        db=db,
        config=cfg,
    )

    week_records = [
        r for r in baseline_records if resolved_start <= r.effective_date <= resolved_end
    ]

    trend = calculate_homework_performance_trend(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=week_records,
        baseline_records=baseline_records,
        mode="weekly",
        config=cfg,
    )
    low_scores = detect_repeated_low_scores(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=week_records,
        config=cfg,
    )
    consistency = calculate_homework_consistency(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=week_records,
        config=cfg,
    )
    sudden_change = detect_sudden_learning_change(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=week_records,
        baseline_records=baseline_records,
        config=cfg,
    )
    workload = analyze_homework_workload(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=week_records,
        baseline_records=baseline_records,
        config=cfg,
    )

    data_quality = _build_data_quality(week_records, cfg)
    subject_perf = _build_subject_performance(week_records, baseline_records, cfg)
    weekly_summary = _compose_summary(
        period_label="week",
        data_quality=data_quality,
        subject_performance=subject_perf,
        trend=trend,
        low_scores=low_scores,
        consistency=consistency,
        sudden_change=sudden_change,
        workload=workload,
    )

    return {
        "success": True,
        "student_id": int(student_id),
        "student_name": student["full_name"] if student else None,
        "analysis_type": "weekly_homework_intelligence",
        "period": {
            "start_date": resolved_start.isoformat(),
            "end_date": resolved_end.isoformat(),
            "timezone": cfg.timezone,
        },
        "data_quality": data_quality,
        "average_homework_score": trend.get("average_marked_score"),
        "average_homework_percentage": trend.get("average_score_percentage"),
        "subject_performance": subject_perf,
        "homework_performance_trend": trend,
        "repeated_low_score_alert": low_scores,
        "homework_consistency": consistency,
        "sudden_learning_change": sudden_change,
        "homework_workload": workload,
        "weekly_summary": weekly_summary,
    }


# ---------------------------------------------------------------------------
# Historical 60-Day Report
# ---------------------------------------------------------------------------


def _omit_supporting_records(section: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of an analytics section without `supporting_records`."""
    return {k: v for k, v in section.items() if k != "supporting_records"}


def generate_historical_homework_report(
    student_id: int,
    start_date: Optional[date],
    end_date: Optional[date],
    school_id: int,
    *,
    db: Optional[Session] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
    reference_today: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Generate the Historical (default 60-day) Homework Intelligence Report.

    Uses the same consistent output JSON structure as the weekly report with
    `analysis_type = "historical_homework_intelligence"`.
    """
    cfg = config or load_homework_analytics_config()
    resolved_start, resolved_end = resolve_historical_period(
        start_date=start_date,
        end_date=end_date,
        config=cfg,
        reference_today=reference_today,
    )

    baseline_start = min(
        resolved_start,
        resolved_end - timedelta(days=cfg.historical_lookback_days - 1),
    )
    student, baseline_records = _fetch_context_and_records(
        student_id=student_id,
        school_id=school_id,
        baseline_start=baseline_start,
        end_date=resolved_end,
        db=db,
        config=cfg,
    )

    period_records = [
        r for r in baseline_records if resolved_start <= r.effective_date <= resolved_end
    ]

    trend = calculate_homework_performance_trend(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        mode="historical",
        config=cfg,
    )
    low_scores = detect_repeated_low_scores(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        config=cfg,
    )
    consistency = calculate_homework_consistency(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        config=cfg,
    )
    sudden_change = detect_sudden_learning_change(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        config=cfg,
    )
    workload = analyze_homework_workload(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        config=cfg,
    )

    data_quality = _build_data_quality(period_records, cfg)
    subject_perf = _build_subject_performance(period_records, baseline_records, cfg)
    summary = _compose_summary(
        period_label="period",
        data_quality=data_quality,
        subject_performance=subject_perf,
        trend=trend,
        low_scores=low_scores,
        consistency=consistency,
        sudden_change=sudden_change,
        workload=workload,
    )

    return {
        "success": True,
        "student_id": int(student_id),
        "student_name": student["full_name"] if student else None,
        "analysis_type": "historical_homework_intelligence",
        "period": {
            "start_date": resolved_start.isoformat(),
            "end_date": resolved_end.isoformat(),
            "timezone": cfg.timezone,
        },
        "data_quality": data_quality,
        "average_homework_score": trend.get("average_marked_score"),
        "average_homework_percentage": trend.get("average_score_percentage"),
        "subject_performance": subject_perf,
        "homework_performance_trend": _omit_supporting_records(trend),
        "repeated_low_score_alert": _omit_supporting_records(low_scores),
        "homework_consistency": _omit_supporting_records(consistency),
        "sudden_learning_change": _omit_supporting_records(sudden_change),
        "homework_workload": _omit_supporting_records(workload),
        "weekly_summary": summary,
    }


# ---------------------------------------------------------------------------
# Teacher Analytical View
# ---------------------------------------------------------------------------


def generate_teacher_homework_view(
    student_id: int,
    start_date: Optional[date],
    end_date: Optional[date],
    school_id: int,
    *,
    db: Optional[Session] = None,
    config: Optional[HomeworkAnalyticsConfig] = None,
    reference_today: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Generate the detailed Teacher Analytical View.

    Includes:
    - 60-day performance chart series with class average comparison (where available)
    - Weekly score trend & subject-wise comparison vs class average
    - Repeated low-score evidence records
    - Marking coverage & workload calendar
    - Structured evidence-backed insights answering:
      what_changed, when_did_it_change, supporting_data, confidence, recommended_action.
    - Never exposes public student rankings or punitive labels.
    """
    cfg = config or load_homework_analytics_config()
    resolved_start, resolved_end = resolve_historical_period(
        start_date=start_date,
        end_date=end_date,
        config=cfg,
        reference_today=reference_today,
    )
    baseline_start = min(
        resolved_start,
        resolved_end - timedelta(days=cfg.historical_lookback_days - 1),
    )

    if db is not None:
        student = fetch_student_identity(db, student_id, school_id)
        raw_rows = fetch_student_homework_records(
            db, student_id, school_id, baseline_start, resolved_end
        )
        baseline_records = normalize_homework_records(raw_rows, cfg)
        period_records = [
            r for r in baseline_records if resolved_start <= r.effective_date <= resolved_end
        ]
        class_averages = fetch_class_homework_averages(
            db,
            school_id,
            [r.homework_id for r in period_records],
            min_valid_score=cfg.min_valid_score,
            max_valid_score=cfg.max_valid_score,
        )
    else:
        from app.database.connection import SessionLocal

        with SessionLocal() as session:
            student = fetch_student_identity(session, student_id, school_id)
            raw_rows = fetch_student_homework_records(
                session, student_id, school_id, baseline_start, resolved_end
            )
            baseline_records = normalize_homework_records(raw_rows, cfg)
            period_records = [
                r for r in baseline_records if resolved_start <= r.effective_date <= resolved_end
            ]
            class_averages = fetch_class_homework_averages(
                session,
                school_id,
                [r.homework_id for r in period_records],
                min_valid_score=cfg.min_valid_score,
                max_valid_score=cfg.max_valid_score,
            )

    trend = calculate_homework_performance_trend(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        mode="historical",
        config=cfg,
    )
    low_scores = detect_repeated_low_scores(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        config=cfg,
    )
    consistency = calculate_homework_consistency(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        config=cfg,
    )
    sudden_change = detect_sudden_learning_change(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        config=cfg,
    )
    workload = analyze_homework_workload(
        student_id,
        resolved_start,
        resolved_end,
        school_id,
        records=period_records,
        baseline_records=baseline_records,
        config=cfg,
    )

    data_quality = _build_data_quality(period_records, cfg)
    subject_comparison = _build_subject_performance(
        period_records, baseline_records, cfg, class_averages=class_averages
    )

    # 60-day chronological performance chart with class average comparison
    performance_chart: List[Dict[str, Any]] = []
    for rec in period_records:
        cls_info = class_averages.get(rec.homework_id, {})
        performance_chart.append(
            {
                "date": rec.effective_date.isoformat(),
                "due_date": rec.due_date.isoformat() if rec.due_date else None,
                "homework_id": rec.homework_id,
                "title": rec.title,
                "subject_name": rec.subject_name,
                "student_score": rec.score,
                "student_score_percentage": score_to_percentage(rec.score, cfg.max_valid_score),
                "is_marked": rec.is_marked,
                "class_average_score": cls_info.get("class_average_score"),
                "class_average_percentage": cls_info.get("class_average_percentage"),
                "class_marked_count": cls_info.get("class_marked_count", 0),
            }
        )

    # Structured teacher insights answering the 5 mandatory evidence questions
    insights: List[Dict[str, Any]] = [
        {
            "category": "performance_trend",
            "status": trend["status"],
            "what_changed": (
                f"Homework performance trend is {trend['status']} "
                f"(recent {trend['recent_period_average']}/5 vs previous {trend['previous_period_average']}/5)."
                if trend["status"] != "insufficient_data"
                else "Insufficient marked homework to establish a performance trend."
            ),
            "when_did_it_change": (
                f"{trend['comparison_windows']['recent']['start_date']} to "
                f"{trend['comparison_windows']['recent']['end_date']} vs "
                f"{trend['comparison_windows']['previous']['start_date']} to "
                f"{trend['comparison_windows']['previous']['end_date']}"
            ),
            "supporting_data": {
                "recent_average": trend["recent_period_average"],
                "previous_average": trend["previous_period_average"],
                "baseline_average": trend["baseline_average"],
                "score_change_percentage": trend["score_change_percentage"],
                "records": trend["supporting_records"],
            },
            "confidence": trend["confidence"],
            "recommended_action": trend["teacher_recommendation"],
        },
        {
            "category": "repeated_low_scores",
            "status": low_scores["status"],
            "what_changed": (
                f"{low_scores['low_score_count']} low score(s) out of {low_scores['total_marked_homework']} marked "
                f"(max consecutive streak: {low_scores['consecutive_low_score_count']})."
            ),
            "when_did_it_change": (
                f"{low_scores['triggering_records'][0]['date']} to {low_scores['triggering_records'][-1]['date']}"
                if low_scores["triggering_records"]
                else f"{resolved_start.isoformat()} to {resolved_end.isoformat()}"
            ),
            "supporting_data": {
                "low_score_count": low_scores["low_score_count"],
                "low_score_percentage": low_scores["low_score_percentage"],
                "consecutive_low_score_count": low_scores["consecutive_low_score_count"],
                "subjects_with_repeated_low_scores": low_scores["subjects_with_repeated_low_scores"],
                "records": low_scores["triggering_records"] or low_scores["supporting_records"],
            },
            "confidence": low_scores["confidence"],
            "recommended_action": low_scores["teacher_recommendation"],
        },
        {
            "category": "homework_consistency",
            "status": consistency["consistency_status"],
            "what_changed": (
                f"Consistency is {consistency['consistency_status']} with "
                f"{consistency['marking_coverage_percentage']}% marking coverage "
                f"and longest gap of {consistency['longest_gap_days']} day(s)."
            ),
            "when_did_it_change": f"{resolved_start.isoformat()} to {resolved_end.isoformat()}",
            "supporting_data": {
                "marking_coverage_percentage": consistency["marking_coverage_percentage"],
                "weeks_with_marked_homework": consistency["weeks_with_marked_homework"],
                "weeks_with_no_marked_homework": consistency["weeks_with_no_marked_homework"],
                "longest_gap_days": consistency["longest_gap_days"],
                "weekly_activity": consistency["weekly_activity"],
            },
            "confidence": consistency["confidence"],
            "recommended_action": consistency["teacher_recommendation"],
        },
        {
            "category": "sudden_learning_change",
            "status": sudden_change["status"],
            "what_changed": (
                f"Short-term change is {sudden_change['status']} "
                f"(latest 7d: {sudden_change['recent_average_score']}/5 vs previous 7d: "
                f"{sudden_change['previous_average_score']}/5; 60d baseline: {sudden_change['baseline_average_score']}/5)."
            ),
            "when_did_it_change": (
                f"{sudden_change['comparison_windows']['recent_7_days']['start_date']} to "
                f"{sudden_change['comparison_windows']['recent_7_days']['end_date']}"
            ),
            "supporting_data": {
                "recent_average_score": sudden_change["recent_average_score"],
                "previous_average_score": sudden_change["previous_average_score"],
                "baseline_average_score": sudden_change["baseline_average_score"],
                "score_change_percentage": sudden_change["score_change_percentage"],
                "records": sudden_change["supporting_records"],
            },
            "confidence": sudden_change["confidence"],
            "recommended_action": sudden_change["teacher_recommendation"],
        },
        {
            "category": "homework_workload",
            "status": workload["workload_status"],
            "what_changed": (
                f"Workload status is {workload['workload_status']} "
                f"({workload['assignments_due']} assignments due; peak {workload['max_assignments_in_3_consecutive_days']} in 3 days)."
            ),
            "when_did_it_change": (
                f"{workload['peak_3_day_window']['start_date']} to {workload['peak_3_day_window']['end_date']}"
                if workload.get("peak_3_day_window")
                else f"{resolved_start.isoformat()} to {resolved_end.isoformat()}"
            ),
            "supporting_data": {
                "assignments_due": workload["assignments_due"],
                "workload_change_percentage": workload["workload_change_percentage"],
                "overload_signals": workload["overload_signals"],
                "performance_during_workload": workload["performance_during_workload"],
                "records": workload["supporting_records"],
            },
            "confidence": workload["confidence"],
            "recommended_action": workload["teacher_recommendation"],
        },
    ]

    summary = _compose_summary(
        period_label="period",
        data_quality=data_quality,
        subject_performance=subject_comparison,
        trend=trend,
        low_scores=low_scores,
        consistency=consistency,
        sudden_change=sudden_change,
        workload=workload,
    )

    return {
        "success": True,
        "student_id": int(student_id),
        "student_name": student["full_name"] if student else None,
        "class_id": student["class_id"] if student else None,
        "class_name": student.get("class_name") if student else None,
        "analysis_type": "teacher_homework_analytical_view",
        "period": {
            "start_date": resolved_start.isoformat(),
            "end_date": resolved_end.isoformat(),
            "timezone": cfg.timezone,
        },
        "data_quality": data_quality,
        "performance_chart_60_days": performance_chart,
        "weekly_score_trend": consistency["weekly_activity"],
        "subject_comparison": subject_comparison,
        "repeated_low_score_assignments": low_scores["triggering_records"] or low_scores["supporting_records"],
        "marking_coverage": {
            "total_assignments": data_quality["total_assignments"],
            "marked_assignments": data_quality["marked_assignments"],
            "unmarked_assignments": data_quality["unmarked_assignments"],
            "marking_coverage_percentage": data_quality["marking_coverage_percentage"],
            "data_limitation_note": consistency["data_quality_distinction"]["data_limitation_note"],
        },
        "workload_calendar": workload["daily_workload"],
        "homework_performance_trend": trend,
        "repeated_low_score_alert": low_scores,
        "homework_consistency": consistency,
        "sudden_learning_change": sudden_change,
        "homework_workload": workload,
        "insights": insights,
        "suggested_teaching_support": summary["teacher_recommendation"],
        "weekly_summary": summary,
    }
