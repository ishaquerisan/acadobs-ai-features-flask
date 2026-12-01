"""Overall Teacher Score Calculator, Weight Normalization, Missing-Data Handling, and Fair Ranking."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.academic_scoring import TeacherAcademicResult
from app.services.teacher_performance_scoring.achievement_scoring import TeacherAchievementResult
from app.services.teacher_performance_scoring.app_engagement_scoring import (
    TeacherAppEngagementResult,
)
from app.services.teacher_performance_scoring.attendance_scoring import TeacherAttendanceMgmtResult
from app.services.teacher_performance_scoring.common import TeacherAssignmentContext
from app.services.teacher_performance_scoring.duty_scoring import TeacherDutyResult
from app.services.teacher_performance_scoring.homework_scoring import TeacherHomeworkResult
from app.services.teacher_performance_scoring.parent_communication_scoring import (
    TeacherParentCommResult,
)
from app.services.teacher_performance_scoring.professional_attendance_scoring import (
    TeacherProfessionalAttendanceResult,
)
from app.services.teacher_performance_scoring.student_progress_scoring import (
    TeacherStudentProgressResult,
)

COMPONENT_KEYS: Tuple[str, ...] = (
    "academic",
    "homework",
    "attendance",
    "student_progress",
    "parent_communication",
    "professional_attendance",
    "duty",
    "achievement",
    "app_engagement",
)


def round2(value: Optional[float]) -> Optional[Decimal]:
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _availability_state(available: bool, score: Optional[float], reason: Optional[str]) -> str:
    if available and score is not None:
        return "genuine_zero" if score == 0.0 else "scored"
    if reason in ("no_assigned_duties", "no_eligible_duties_in_period"):
        return "no_eligible_records"
    if reason in (
        "no_school_achievement_activity",
        "no_teacher_achievements_in_period",
        "no_applicable_engagement_activity",
    ):
        return "not_applicable"
    return "missing_data"


@dataclass
class ComputedTeacherScore:
    """Complete computed snapshot payload for one teacher before persistence."""

    teacher_id: int
    school_id: int
    comparison_group: str

    academic_score: Optional[Decimal]
    homework_score: Optional[Decimal]
    attendance_score: Optional[Decimal]
    student_progress_score: Optional[Decimal]
    parent_communication_score: Optional[Decimal]
    professional_attendance_score: Optional[Decimal]
    duty_score: Optional[Decimal]
    achievement_score: Optional[Decimal]
    app_engagement_score: Optional[Decimal]

    academic_contribution: Optional[Decimal]
    homework_contribution: Optional[Decimal]
    attendance_contribution: Optional[Decimal]
    student_progress_contribution: Optional[Decimal]
    parent_communication_contribution: Optional[Decimal]
    professional_attendance_contribution: Optional[Decimal]
    duty_contribution: Optional[Decimal]
    achievement_contribution: Optional[Decimal]
    app_engagement_contribution: Optional[Decimal]

    overall_score: Optional[Decimal]
    effective_weights: Dict[str, Any]
    component_availability: Dict[str, Any]
    component_details: Dict[str, Any]
    calculation_status: str  # 'completed' | 'insufficient_data'
    rank_in_school: Optional[int] = None


def combine_teacher_components(
    ctx: TeacherAssignmentContext,
    academic: TeacherAcademicResult,
    homework: TeacherHomeworkResult,
    attendance: TeacherAttendanceMgmtResult,
    student_progress: TeacherStudentProgressResult,
    parent_comm: TeacherParentCommResult,
    prof_attendance: TeacherProfessionalAttendanceResult,
    duty: TeacherDutyResult,
    achievement: TeacherAchievementResult,
    app_engagement: TeacherAppEngagementResult,
    config: TeacherScoringConfig,
) -> ComputedTeacherScore:
    """
    Normalize and combine all nine components into an overall score out of 100.

    Missing/unavailable components are never replaced with 0; their base weights are
    excluded from the denominator and remaining weights are normalized proportionally.
    When total available base weight is below `config.min_available_weight_threshold`,
    status is set to `insufficient_data` with `overall_score = None`.
    """
    base_weights = config.component_weights

    raw_scores: Dict[str, Optional[float]] = {
        "academic": academic.score if academic.available else None,
        "homework": homework.score if homework.available else None,
        "attendance": attendance.score if attendance.available else None,
        "student_progress": student_progress.score if student_progress.available else None,
        "parent_communication": parent_comm.score if parent_comm.available else None,
        "professional_attendance": prof_attendance.score if prof_attendance.available else None,
        "duty": duty.score if duty.available else None,
        "achievement": achievement.score if achievement.available else None,
        "app_engagement": app_engagement.score if app_engagement.available else None,
    }

    component_availability: Dict[str, Any] = {
        "academic": {
            "available": academic.available,
            "state": _availability_state(academic.available, academic.score, academic.reason),
            "configured_weight": base_weights["academic"],
            "reason": academic.reason,
        },
        "homework": {
            "available": homework.available,
            "state": _availability_state(homework.available, homework.score, homework.reason),
            "configured_weight": base_weights["homework"],
            "reason": homework.reason,
        },
        "attendance": {
            "available": attendance.available,
            "state": _availability_state(attendance.available, attendance.score, attendance.reason),
            "configured_weight": base_weights["attendance"],
            "reason": attendance.reason,
        },
        "student_progress": {
            "available": student_progress.available,
            "state": _availability_state(
                student_progress.available, student_progress.score, student_progress.reason
            ),
            "configured_weight": base_weights["student_progress"],
            "reason": student_progress.reason,
        },
        "parent_communication": {
            "available": parent_comm.available,
            "state": _availability_state(parent_comm.available, parent_comm.score, parent_comm.reason),
            "configured_weight": base_weights["parent_communication"],
            "reason": parent_comm.reason,
        },
        "professional_attendance": {
            "available": prof_attendance.available,
            "state": _availability_state(
                prof_attendance.available, prof_attendance.score, prof_attendance.reason
            ),
            "configured_weight": base_weights["professional_attendance"],
            "reason": prof_attendance.reason,
        },
        "duty": {
            "available": duty.available,
            "state": _availability_state(duty.available, duty.score, duty.reason),
            "configured_weight": base_weights["duty"],
            "reason": duty.reason,
        },
        "achievement": {
            "available": achievement.available,
            "state": _availability_state(achievement.available, achievement.score, achievement.reason),
            "configured_weight": base_weights["achievement"],
            "reason": achievement.reason,
        },
        "app_engagement": {
            "available": app_engagement.available,
            "state": _availability_state(
                app_engagement.available, app_engagement.score, app_engagement.reason
            ),
            "configured_weight": base_weights["app_engagement"],
            "reason": app_engagement.reason,
        },
    }

    deduction_reasons: List[Dict[str, str]] = []
    for comp_name, res_obj in (
        ("academic", academic),
        ("homework", homework),
        ("attendance", attendance),
        ("student_progress", student_progress),
        ("parent_communication", parent_comm),
        ("professional_attendance", prof_attendance),
        ("duty", duty),
        ("achievement", achievement),
        ("app_engagement", app_engagement),
    ):
        for msg in res_obj.deduction_reasons:
            deduction_reasons.append({"component": comp_name, "reason": msg})

    component_details: Dict[str, Any] = {
        "workload": {
            "comparison_group": ctx.comparison_group,
            "homeroom_class_id": ctx.homeroom_class_id,
            "assigned_class_ids": sorted(ctx.assigned_class_ids),
            "assigned_subject_ids": sorted(ctx.assigned_subject_ids),
            "timetable_slot_count": ctx.timetable_slot_count,
            "rank_in_comparison_group": None,
        },
        "academic": {
            "assessment_count": academic.assessment_count,
            "total_mark_rows": academic.total_mark_rows,
            "valid_mark_rows": academic.valid_mark_rows,
            "completeness_score": academic.completeness_score,
            "accuracy_score": academic.accuracy_score,
            "timeliness_score": academic.timeliness_score,
            "exam_fulfillment_score": academic.exam_fulfillment_score,
            "expected_exam_count": academic.expected_exam_count,
            "fulfilled_exam_count": academic.fulfilled_exam_count,
            "effective_metric_weights": academic.effective_metric_weights,
            "deduction_reasons": academic.deduction_reasons,
        },
        "homework": {
            "homework_count": homework.homework_count,
            "total_assignments": homework.total_assignments,
            "submitted_count": homework.submitted_count,
            "reviewed_count": homework.reviewed_count,
            "targeting_score": homework.targeting_score,
            "timeliness_score": homework.timeliness_score,
            "review_score": homework.review_score,
            "alignment_score": homework.alignment_score,
            "effective_metric_weights": homework.effective_metric_weights,
            "deduction_reasons": homework.deduction_reasons,
        },
        "attendance": {
            "session_count": attendance.session_count,
            "expected_days": attendance.expected_days,
            "covered_days": attendance.covered_days,
            "completeness_score": attendance.completeness_score,
            "timeliness_score": attendance.timeliness_score,
            "coverage_score": attendance.coverage_score,
            "effective_metric_weights": attendance.effective_metric_weights,
            "deduction_reasons": attendance.deduction_reasons,
        },
        "student_progress": {
            "assessed_student_count": student_progress.assessed_student_count,
            "competency_record_count": student_progress.competency_record_count,
            "co_scholastic_record_count": student_progress.co_scholastic_record_count,
            "student_coverage_score": student_progress.student_coverage_score,
            "indicator_completeness_score": student_progress.indicator_completeness_score,
            "documentation_quality_score": student_progress.documentation_quality_score,
            "effective_metric_weights": student_progress.effective_metric_weights,
            "deduction_reasons": student_progress.deduction_reasons,
        },
        "parent_communication": {
            "parent_queries_count": parent_comm.parent_queries_count,
            "responded_queries_count": parent_comm.responded_queries_count,
            "outbound_messages_count": parent_comm.outbound_messages_count,
            "parent_notes_count": parent_comm.parent_notes_count,
            "query_response_rate_score": parent_comm.query_response_rate_score,
            "response_timeliness_score": parent_comm.response_timeliness_score,
            "documentation_quality_score": parent_comm.documentation_quality_score,
            "effective_metric_weights": parent_comm.effective_metric_weights,
            "deduction_reasons": parent_comm.deduction_reasons,
        },
        "professional_attendance": {
            "eligible_days": prof_attendance.eligible_days,
            "present_count": prof_attendance.present_count,
            "late_count": prof_attendance.late_count,
            "half_day_count": prof_attendance.half_day_count,
            "absent_count": prof_attendance.absent_count,
            "leave_excluded_count": prof_attendance.leave_excluded_count,
            "approved_leave_excused_count": prof_attendance.approved_leave_excused_count,
            "presence_score": prof_attendance.presence_score,
            "punctuality_score": prof_attendance.punctuality_score,
            "effective_metric_weights": prof_attendance.effective_metric_weights,
            "deduction_reasons": prof_attendance.deduction_reasons,
        },
        "duty": {
            "eligible_count": duty.eligible_count,
            "completed_count": duty.completed_count,
            "on_time_count": duty.on_time_count,
            "late_count": duty.late_count,
            "pending_excluded_count": duty.pending_excluded_count,
            "overdue_count": duty.overdue_count,
            "fallback_timing_count": duty.fallback_timing_count,
            "duty_items": duty.duty_items,
            "deduction_reasons": duty.deduction_reasons,
        },
        "achievement": {
            "achievement_count": achievement.achievement_count,
            "class_level_count": achievement.class_level_count,
            "invalid_records_ignored": achievement.invalid_records_ignored,
            "avg_quality_score": achievement.avg_quality_score,
            "deduction_reasons": achievement.deduction_reasons,
        },
        "app_engagement": {
            "active_days_count": app_engagement.active_days_count,
            "school_active_days_count": app_engagement.school_active_days_count,
            "applicable_domains_count": app_engagement.applicable_domains_count,
            "used_domains_count": app_engagement.used_domains_count,
            "actionable_items_total": app_engagement.actionable_items_total,
            "actionable_items_resolved": app_engagement.actionable_items_resolved,
            "active_day_consistency_score": app_engagement.active_day_consistency_score,
            "domain_adoption_score": app_engagement.domain_adoption_score,
            "task_responsiveness_score": app_engagement.task_responsiveness_score,
            "effective_metric_weights": app_engagement.effective_metric_weights,
            "deduction_reasons": app_engagement.deduction_reasons,
        },
        "deduction_reasons": deduction_reasons,
    }

    available_keys = [k for k in COMPONENT_KEYS if raw_scores[k] is not None]
    total_available_base_weight = sum(base_weights[k] for k in available_keys)

    if not available_keys or total_available_base_weight < config.min_available_weight_threshold:
        return ComputedTeacherScore(
            teacher_id=ctx.teacher_id,
            school_id=ctx.school_id,
            comparison_group=ctx.comparison_group,
            academic_score=round2(raw_scores["academic"]),
            homework_score=round2(raw_scores["homework"]),
            attendance_score=round2(raw_scores["attendance"]),
            student_progress_score=round2(raw_scores["student_progress"]),
            parent_communication_score=round2(raw_scores["parent_communication"]),
            professional_attendance_score=round2(raw_scores["professional_attendance"]),
            duty_score=round2(raw_scores["duty"]),
            achievement_score=round2(raw_scores["achievement"]),
            app_engagement_score=round2(raw_scores["app_engagement"]),
            academic_contribution=None,
            homework_contribution=None,
            attendance_contribution=None,
            student_progress_contribution=None,
            parent_communication_contribution=None,
            professional_attendance_contribution=None,
            duty_contribution=None,
            achievement_contribution=None,
            app_engagement_contribution=None,
            overall_score=None,
            effective_weights={
                "configured": dict(base_weights),
                "effective": {},
                "available_base_weight_sum": round(total_available_base_weight, 6),
                "insufficient_data_threshold": config.min_available_weight_threshold,
            },
            component_availability=component_availability,
            component_details=component_details,
            calculation_status="insufficient_data",
            rank_in_school=None,
        )

    effective_weights = {
        k: base_weights[k] / total_available_base_weight for k in available_keys
    }

    contributions: Dict[str, Optional[float]] = {}
    overall_unrounded = 0.0
    for k in COMPONENT_KEYS:
        val = raw_scores[k]
        if val is None:
            contributions[k] = None
        else:
            contrib = val * effective_weights[k]
            contributions[k] = contrib
            overall_unrounded += contrib

    rounded_effective = {k: round(w, 6) for k, w in effective_weights.items()}
    drift = round(1.0 - sum(rounded_effective.values()), 6)
    if drift != 0.0 and rounded_effective:
        largest = max(rounded_effective, key=lambda key: rounded_effective[key])
        rounded_effective[largest] = round(rounded_effective[largest] + drift, 6)

    for k in COMPONENT_KEYS:
        component_availability[k]["effective_weight"] = rounded_effective.get(k, 0.0)

    effective_weights_payload: Dict[str, Any] = {
        "configured": dict(base_weights),
        "effective": rounded_effective,
        "available_base_weight_sum": round(total_available_base_weight, 6),
    }

    return ComputedTeacherScore(
        teacher_id=ctx.teacher_id,
        school_id=ctx.school_id,
        comparison_group=ctx.comparison_group,
        academic_score=round2(raw_scores["academic"]),
        homework_score=round2(raw_scores["homework"]),
        attendance_score=round2(raw_scores["attendance"]),
        student_progress_score=round2(raw_scores["student_progress"]),
        parent_communication_score=round2(raw_scores["parent_communication"]),
        professional_attendance_score=round2(raw_scores["professional_attendance"]),
        duty_score=round2(raw_scores["duty"]),
        achievement_score=round2(raw_scores["achievement"]),
        app_engagement_score=round2(raw_scores["app_engagement"]),
        academic_contribution=round2(contributions["academic"]),
        homework_contribution=round2(contributions["homework"]),
        attendance_contribution=round2(contributions["attendance"]),
        student_progress_contribution=round2(contributions["student_progress"]),
        parent_communication_contribution=round2(contributions["parent_communication"]),
        professional_attendance_contribution=round2(contributions["professional_attendance"]),
        duty_contribution=round2(contributions["duty"]),
        achievement_contribution=round2(contributions["achievement"]),
        app_engagement_contribution=round2(contributions["app_engagement"]),
        overall_score=round2(overall_unrounded),
        effective_weights=effective_weights_payload,
        component_availability=component_availability,
        component_details=component_details,
        calculation_status="completed",
        rank_in_school=None,
    )


def _apply_competition_ranking(items: List[ComputedTeacherScore], set_field: str) -> None:
    items.sort(key=lambda s: (-s.overall_score, s.teacher_id))  # type: ignore[operator]
    prev_score: Optional[Decimal] = None
    current_rank = 0
    for pos, item in enumerate(items, start=1):
        if prev_score is None or item.overall_score != prev_score:
            current_rank = pos
            prev_score = item.overall_score
        if set_field == "school":
            item.rank_in_school = current_rank
        elif set_field == "group":
            item.component_details.setdefault("workload", {})["rank_in_comparison_group"] = current_rank


def assign_school_competition_ranks(scores: Sequence[ComputedTeacherScore]) -> None:
    """
    Assign `rank_in_school` and `rank_in_comparison_group` using competition ranking (1, 2, 2, 4).

    - Partitioned strictly by `school_id`.
    - Teachers with `calculation_status != 'completed'` or `overall_score is None` receive `None`.
    """
    by_school: Dict[int, List[ComputedTeacherScore]] = defaultdict(list)
    by_school_group: Dict[Tuple[int, str], List[ComputedTeacherScore]] = defaultdict(list)

    for item in scores:
        item.rank_in_school = None
        item.component_details.setdefault("workload", {})["rank_in_comparison_group"] = None
        if item.calculation_status == "completed" and item.overall_score is not None:
            by_school[item.school_id].append(item)
            by_school_group[(item.school_id, item.comparison_group)].append(item)

    for group_items in by_school.values():
        _apply_competition_ranking(group_items, "school")

    for peer_items in by_school_group.values():
        _apply_competition_ranking(peer_items, "group")
