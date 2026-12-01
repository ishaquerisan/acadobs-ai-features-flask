"""SQLAlchemy ORM model for the Monthly Teacher Performance Scoring System."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.student_performance import Base


class TeacherPerformanceScore(Base):
    """
    Monthly performance snapshot per teacher (`users.id`), school, and academic year.

    One row per (school_id, teacher_id, academic_year, score_month).
    Component scores store NULL when unavailable/not applicable rather than 0.
    """

    __tablename__ = "teacher_performance_scores"
    __table_args__ = (
        UniqueConstraint(
            "school_id",
            "teacher_id",
            "academic_year",
            "score_month",
            name="uq_tps_school_teacher_year_month",
        ),
        Index("idx_tps_school_id", "school_id"),
        Index("idx_tps_teacher_id", "teacher_id"),
        Index("idx_tps_academic_year", "academic_year"),
        Index("idx_tps_score_month", "score_month"),
        Index("idx_tps_school_month", "school_id", "score_month"),
        Index("idx_tps_school_overall", "school_id", "overall_score"),
        Index(
            "idx_tps_school_year_month_status",
            "school_id",
            "academic_year",
            "score_month",
            "calculation_status",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    school_id: Mapped[int] = mapped_column(Integer, nullable=False)
    teacher_id: Mapped[int] = mapped_column(Integer, nullable=False)
    academic_year: Mapped[str] = mapped_column(String(255), nullable=False)
    score_month: Mapped[date] = mapped_column(Date, nullable=False)
    period_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    period_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    # Nine component scores (0.00 - 100.00; NULL when unavailable)
    academic_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    homework_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    attendance_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    student_progress_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    parent_communication_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    professional_attendance_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    duty_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    achievement_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    app_engagement_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)

    # Weighted contributions
    academic_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    homework_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    attendance_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    student_progress_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    parent_communication_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    professional_attendance_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    duty_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    achievement_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    app_engagement_contribution: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)

    # Overall & audit metadata
    overall_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    effective_weights: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    component_availability: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    component_details: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    rank_in_school: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    calculation_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="completed"
    )
    calculation_version: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    calculated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
