"""Component I: Application Engagement Scoring (5% base weight).

Measures meaningful teacher workflow engagement without rewarding raw record volume,
login frequency alone, repeated edits, or automated/admin activity:
- Active Day Consistency (45%): distinct active days where meaningful teacher work was recorded
  relative to active school days in the period (never rewards spamming multiple records per day).
- Domain Adoption (35%): fraction of applicable teacher workflow domains meaningfully used
  (academic marks, homework, attendance, student progress, parent communication, duties, achievements).
- Task Responsiveness (20%): resolution ratio of actionable in-app queues
  (eligible duties completed + parent queries answered + submitted online homework reviewed).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Set

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.academic_scoring import TeacherAcademicResult
from app.services.teacher_performance_scoring.achievement_scoring import TeacherAchievementResult
from app.services.teacher_performance_scoring.attendance_scoring import TeacherAttendanceMgmtResult
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    combine_weighted_submetrics,
)
from app.services.teacher_performance_scoring.duty_scoring import TeacherDutyResult
from app.services.teacher_performance_scoring.homework_scoring import TeacherHomeworkResult
from app.services.teacher_performance_scoring.parent_communication_scoring import (
    TeacherParentCommResult,
)
from app.services.teacher_performance_scoring.student_progress_scoring import (
    TeacherStudentProgressResult,
)


@dataclass(frozen=True)
class TeacherAppEngagementResult:
    available: bool
    score: Optional[float]
    active_days_count: int = 0
    school_active_days_count: int = 0
    applicable_domains_count: int = 0
    used_domains_count: int = 0
    actionable_items_total: int = 0
    actionable_items_resolved: int = 0
    active_day_consistency_score: Optional[float] = None
    domain_adoption_score: Optional[float] = None
    task_responsiveness_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_app_engagement_score(
    ctx: TeacherAssignmentContext,
    academic: TeacherAcademicResult,
    homework: TeacherHomeworkResult,
    attendance: TeacherAttendanceMgmtResult,
    student_progress: TeacherStudentProgressResult,
    parent_comm: TeacherParentCommResult,
    duty: TeacherDutyResult,
    achievement: TeacherAchievementResult,
    school_active_days_count: int,
    config: TeacherScoringConfig,
) -> TeacherAppEngagementResult:
    """Pure deterministic computation of Component I for one teacher."""
    active_dates: Set[date] = set()
    active_dates.update(academic.active_dates)
    active_dates.update(homework.active_dates)
    active_dates.update(attendance.active_dates)
    active_dates.update(student_progress.active_dates)
    active_dates.update(parent_comm.active_dates)
    active_dates.update(duty.active_dates)
    active_dates.update(achievement.active_dates)

    # Determine applicable workflow domains for this teacher's actual responsibilities
    has_classes = bool(ctx.assigned_class_ids)
    domain_used: Dict[str, bool] = {}

    if has_classes or academic.available:
        domain_used["academic"] = academic.assessment_count > 0
    if has_classes or homework.available:
        domain_used["homework"] = homework.homework_count > 0
    if ctx.homeroom_class_id is not None or attendance.available:
        domain_used["attendance"] = attendance.session_count > 0
    if student_progress.available:
        domain_used["student_progress"] = (
            student_progress.competency_record_count + student_progress.co_scholastic_record_count
        ) > 0
    if parent_comm.available:
        domain_used["parent_communication"] = (
            parent_comm.responded_queries_count
            + parent_comm.outbound_messages_count
            + parent_comm.parent_notes_count
        ) > 0
    if duty.available:
        domain_used["duty"] = duty.completed_count > 0
    if achievement.available:
        domain_used["achievement"] = achievement.achievement_count > 0

    applicable_domains = len(domain_used)
    used_domains = sum(1 for used in domain_used.values() if used)

    if applicable_domains == 0 and not active_dates:
        return TeacherAppEngagementResult(
            available=False,
            score=None,
            reason="no_applicable_engagement_activity",
        )

    # Actionable responsiveness across real pending tasks
    actionable_total = (
        duty.eligible_count
        + parent_comm.parent_queries_count
        + homework.submitted_count
    )
    actionable_resolved = (
        duty.completed_count
        + parent_comm.responded_queries_count
        + homework.reviewed_count
    )

    # If the teacher has zero meaningful actions AND school itself had zero active days in the period,
    # mark unavailable instead of an artificial zero.
    if used_domains == 0 and not active_dates and school_active_days_count == 0:
        return TeacherAppEngagementResult(
            available=False,
            score=None,
            reason="no_school_or_teacher_app_activity",
        )

    # 1. Active day consistency (cap at 100%, never rewards volume on same day)
    benchmark_days = max(school_active_days_count, len(active_dates))
    if benchmark_days > 0:
        active_day_consistency_score: Optional[float] = round(
            min((len(active_dates) / benchmark_days) * 100.0, 100.0), 2
        )
    else:
        active_day_consistency_score = None

    # 2. Domain adoption
    domain_adoption_score: Optional[float] = (
        round((used_domains / applicable_domains) * 100.0, 2)
        if applicable_domains > 0
        else None
    )

    # 3. Task responsiveness
    task_responsiveness_score: Optional[float] = (
        round(min((actionable_resolved / actionable_total) * 100.0, 100.0), 2)
        if actionable_total > 0
        else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {
            "active_day_consistency": active_day_consistency_score,
            "domain_adoption": domain_adoption_score,
            "task_responsiveness": task_responsiveness_score,
        },
        config.engagement_metric_weights,
    )

    reasons: List[str] = []
    if domain_adoption_score is not None and domain_adoption_score < 100.0:
        unused = [k for k, v in domain_used.items() if not v]
        reasons.append(f"Unused applicable workflow domain(s): {', '.join(unused)}.")
    if task_responsiveness_score is not None and task_responsiveness_score < 100.0:
        reasons.append(
            f"Resolved {actionable_resolved} of {actionable_total} actionable task(s) (duties/queries/submissions)."
        )

    return TeacherAppEngagementResult(
        available=combined is not None,
        score=combined,
        active_days_count=len(active_dates),
        school_active_days_count=school_active_days_count,
        applicable_domains_count=applicable_domains,
        used_domains_count=used_domains,
        actionable_items_total=actionable_total,
        actionable_items_resolved=actionable_resolved,
        active_day_consistency_score=active_day_consistency_score,
        domain_adoption_score=domain_adoption_score,
        task_responsiveness_score=task_responsiveness_score,
        effective_metric_weights=eff_weights,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_engagement_metrics",
    )
