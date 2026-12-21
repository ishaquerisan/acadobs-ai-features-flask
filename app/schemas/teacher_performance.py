"""Pydantic request and response models for the Monthly Teacher Performance Scoring API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.student_performance import (
    PaginationMeta,
    SchoolSummary,
    normalize_score_month,
)


class RecalculateTeacherScoresRequest(BaseModel):
    """Request body for POST /api/v1/schools/{school_id}/teacher-performance/recalculate."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "score_month": "2026-10-01",
                "force_recalculate": True,
            }
        },
    )

    score_month: date = Field(
        ...,
        description="Snapshot month as YYYY-MM or YYYY-MM-01 (normalized to first day of month).",
        examples=["2026-10-01"],
    )
    force_recalculate: bool = Field(
        default=True,
        description="When true, recalculates and updates existing snapshots for the requested month.",
    )
    teacher_ids: Optional[List[int]] = Field(
        default=None,
        description=(
            "Optional list of teacher user IDs (`users.id`) to recalculate. "
            "Omit, pass null/[], or pass [0] to automatically process all active teachers in the school."
        ),
        examples=[None],
    )

    @field_validator("score_month", mode="before")
    @classmethod
    def _validate_score_month(cls, value: Any) -> date:
        normalized = normalize_score_month(value)
        current_month = datetime.now(ZoneInfo("Asia/Kolkata")).date().replace(day=1)
        if normalized > current_month:
            raise ValueError(
                f"score_month ({normalized.isoformat()}) cannot be in the future beyond {current_month.isoformat()}"
            )
        return normalized

    @field_validator("teacher_ids")
    @classmethod
    def _validate_teacher_ids(cls, value: Optional[List[int]]) -> Optional[List[int]]:
        if value is None:
            return None
        cleaned: List[int] = []
        for tid in value:
            int_tid = int(tid)
            if int_tid < 0:
                raise ValueError("teacher_ids cannot contain negative integers")
            if int_tid > 0:
                cleaned.append(int_tid)
        # Empty list or Swagger placeholder [0] -> None (recalculate all teachers in school)
        return cleaned or None


class TeacherComponentScoresSummary(BaseModel):
    academic_score: Optional[float] = None
    homework_score: Optional[float] = None
    attendance_score: Optional[float] = None
    student_progress_score: Optional[float] = None
    parent_communication_score: Optional[float] = None
    professional_attendance_score: Optional[float] = None
    duty_score: Optional[float] = None
    achievement_score: Optional[float] = None
    app_engagement_score: Optional[float] = None


class TeacherDutyCountSummary(BaseModel):
    completed_count: int = 0
    overdue_count: int = 0
    pending_excluded_count: int = 0


class SchoolTeacherScoreItem(BaseModel):
    teacher_id: int
    teacher_name: str
    teacher_email: Optional[str] = None
    academic_year: str
    score_month: date
    overall_score: Optional[float] = None
    rank_in_school: Optional[int] = None
    rank_in_comparison_group: Optional[int] = None
    comparison_group: Optional[str] = None
    component_scores: TeacherComponentScoresSummary
    duty_summary: TeacherDutyCountSummary
    calculation_status: str
    calculation_version: Optional[str] = None
    calculated_at: datetime


class SchoolTeacherPerformanceListResponse(BaseModel):
    success: bool = True
    school_id: int
    score_month: Optional[date] = None
    academic_year: Optional[str] = None
    pagination: PaginationMeta
    total_records: int
    items: List[SchoolTeacherScoreItem]


class TeacherIdentity(BaseModel):
    id: int
    name: str
    email: Optional[str] = None
    school_id: int
    comparison_group: Optional[str] = None
    homeroom_class_id: Optional[int] = None
    assigned_class_ids: List[int] = Field(default_factory=list)
    assigned_subject_ids: List[int] = Field(default_factory=list)


class TeacherComponentBreakdown(BaseModel):
    score: Optional[float] = None
    contribution: Optional[float] = None
    configured_weight: Optional[float] = None
    effective_weight: Optional[float] = None
    available: bool
    state: Optional[str] = None
    reason: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class TeacherHistoryItem(BaseModel):
    academic_year: str
    score_month: date
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    overall_score: Optional[float] = None
    score_change_from_previous: Optional[float] = None
    rank_in_school: Optional[int] = None
    component_scores: TeacherComponentScoresSummary
    calculation_status: str
    calculation_version: Optional[str] = None
    calculated_at: datetime


class TeacherPerformanceDetailData(BaseModel):
    teacher: TeacherIdentity
    school: SchoolSummary
    academic_year: Optional[str] = None
    score_month: Optional[date] = None
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    overall_score: Optional[float] = None
    rank_in_school: Optional[int] = None
    rank_in_comparison_group: Optional[int] = None
    components: Dict[str, TeacherComponentBreakdown]
    dashboard_summary: Dict[str, Any]
    effective_weights: Optional[Dict[str, Any]] = None
    component_availability: Optional[Dict[str, Any]] = None
    component_details: Optional[Dict[str, Any]] = None
    monthly_history: List[TeacherHistoryItem] = Field(default_factory=list)
    calculation_status: str
    calculation_version: Optional[str] = None
    calculated_at: Optional[datetime] = None
    message: Optional[str] = None


class TeacherPerformanceDetailResponse(BaseModel):
    success: bool = True
    data: TeacherPerformanceDetailData


class TeacherTrendSummary(BaseModel):
    total_snapshots: int
    latest_overall_score: Optional[float] = None
    average_overall_score: Optional[float] = None
    highest_overall_score: Optional[float] = None
    lowest_overall_score: Optional[float] = None


class TeacherPerformanceHistoryResponse(BaseModel):
    success: bool = True
    teacher: Dict[str, Any]
    school: SchoolSummary
    academic_year: Optional[str] = None
    trend_summary: TeacherTrendSummary
    history: List[TeacherHistoryItem]


class TeacherSchoolGenerationSummary(BaseModel):
    school_id: int
    academic_year: str
    score_month: date
    period_start: date
    period_end: date
    total_teachers: int
    processed_teachers: int
    successful_teachers: int
    insufficient_data_teachers: int
    skipped_teachers: int = 0
    failed_teachers: int
    execution_time: float
    calculation_version: str
    errors: List[Dict[str, Any]] = Field(default_factory=list)


class RecalculateTeacherScoresResponse(BaseModel):
    success: bool = True
    message: str
    summary: TeacherSchoolGenerationSummary


TeacherSortByOption = Literal[
    "overall_score",
    "rank_in_school",
    "academic_score",
    "homework_score",
    "attendance_score",
    "student_progress_score",
    "parent_communication_score",
    "professional_attendance_score",
    "duty_score",
    "achievement_score",
    "app_engagement_score",
]
TeacherSortOrderOption = Literal["asc", "desc"]
