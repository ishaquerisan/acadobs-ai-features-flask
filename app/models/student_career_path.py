"""SQLAlchemy ORM model for cached AI-generated Student Career Paths."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, Text, UniqueConstraint, func
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.models.student_performance import Base


class StudentCareerPath(Base):
    """
    Monthly cached AI career path & Top 10 job recommendations per student (`students.id`).

    Managed via `migrations/003_create_student_career_paths.sql` (no runtime DDL).
    """

    __tablename__ = "student_career_paths"
    __table_args__ = (
        UniqueConstraint("student_id", name="uq_scp_student_id"),
        Index("idx_student_career_student_id", "student_id"),
        Index("idx_student_career_school_id", "school_id"),
        Index("idx_student_career_generated_at", "generated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(Integer, nullable=False)
    school_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    career_data: Mapped[str] = mapped_column(
        Text().with_variant(LONGTEXT, "mysql"),
        nullable=False,
    )
    generated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    createdAt: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updatedAt: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
