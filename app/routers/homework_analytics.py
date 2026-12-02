"""REST API endpoints for Homework Intelligence Analytics.

Endpoints:
- GET /api/analytics/homework/student/{student_id}/historical
- GET /api/analytics/homework/student/{student_id}/weekly
- GET /api/analytics/homework/student/{student_id}/teacher

Security & Isolation:
- Uses the existing Acadobs JWT authentication (`get_current_user`) and
  role/ownership authorization (`authorize_student_performance_read`).
- Parents (`guardian`) can only access their own linked children and cannot
  access the teacher-only endpoint.
- Teachers can only access students in their authorized classes (or school-wide
  if explicitly granted via `staff_permissions`).
- `school_id` is NEVER accepted from client input; it is always derived from
  the verified database student record after school-isolation checks pass.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.orm import Session

from app.config.homework_analytics_config import load_homework_analytics_config
from app.database.connection import get_db
from app.dependencies.auth import (
    AuthenticatedUser,
    authorize_student_performance_read,
    get_current_user,
)
from app.services.homework_analytics.reports import (
    generate_historical_homework_report,
    generate_teacher_homework_view,
    generate_weekly_homework_report,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/analytics/homework",
    tags=["Homework Intelligence Analytics"],
)


def _parse_optional_iso_date(raw: Optional[str], field_name: str) -> Optional[date]:
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name}: '{cleaned}'. Expected ISO date format YYYY-MM-DD.",
        )


@router.get(
    "/student/{student_id}/historical",
    summary="Get 60-day (or custom range) historical homework intelligence analytics for a student",
)
def get_student_historical_homework_analytics(
    student_id: int = Path(..., gt=0, description="Canonical student ID (`students.id`)"),
    start_date: Optional[str] = Query(
        default=None,
        description="Optional start date (YYYY-MM-DD). Defaults to 60 days ending on end_date.",
    ),
    end_date: Optional[str] = Query(
        default=None,
        description="Optional end date (YYYY-MM-DD). Defaults to today in Asia/Kolkata.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    student = authorize_student_performance_read(db=db, user=current_user, student_id=student_id)
    verified_school_id = int(student["school_id"])

    parsed_start = _parse_optional_iso_date(start_date, "start_date")
    parsed_end = _parse_optional_iso_date(end_date, "end_date")
    cfg = load_homework_analytics_config()

    try:
        return generate_historical_homework_report(
            student_id=student_id,
            start_date=parsed_start,
            end_date=parsed_end,
            school_id=verified_school_id,
            db=db,
            config=cfg,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to generate historical homework analytics (student_id=%s, school_id=%s)",
            student_id,
            verified_school_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to generate historical homework intelligence analytics",
        )


@router.get(
    "/student/{student_id}/weekly",
    summary="Get weekly parent homework intelligence report for a student",
)
def get_student_weekly_homework_report(
    student_id: int = Path(..., gt=0, description="Canonical student ID (`students.id`)"),
    week_start: Optional[str] = Query(
        default=None,
        description=(
            "Optional week start date (YYYY-MM-DD, Monday of target week). "
            "Defaults to the current calendar week in Asia/Kolkata."
        ),
    ),
    start_date: Optional[str] = Query(
        default=None,
        description="Alias for week_start when requesting a custom previous week (YYYY-MM-DD).",
    ),
    end_date: Optional[str] = Query(
        default=None,
        description="Optional custom week end date (YYYY-MM-DD), clamped to the week's Sunday and today.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    student = authorize_student_performance_read(db=db, user=current_user, student_id=student_id)
    verified_school_id = int(student["school_id"])

    raw_week_start = week_start if (week_start and week_start.strip()) else start_date
    parsed_week_start = _parse_optional_iso_date(raw_week_start, "week_start")
    parsed_end = _parse_optional_iso_date(end_date, "end_date")
    cfg = load_homework_analytics_config()

    try:
        return generate_weekly_homework_report(
            student_id=student_id,
            week_start=parsed_week_start,
            school_id=verified_school_id,
            db=db,
            config=cfg,
            custom_end_date=parsed_end,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to generate weekly homework report (student_id=%s, school_id=%s)",
            student_id,
            verified_school_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to generate weekly homework intelligence report",
        )


@router.get(
    "/student/{student_id}/teacher",
    summary="Get detailed teacher analytical view for a student's homework performance",
)
def get_student_teacher_homework_view(
    student_id: int = Path(..., gt=0, description="Canonical student ID (`students.id`)"),
    start_date: Optional[str] = Query(
        default=None,
        description="Optional start date (YYYY-MM-DD). Defaults to 60 days ending on end_date.",
    ),
    end_date: Optional[str] = Query(
        default=None,
        description="Optional end date (YYYY-MM-DD). Defaults to today in Asia/Kolkata.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    if current_user.role not in ("superadmin", "admin", "teacher", "staff"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Teacher analytical view is restricted to authorized teachers and school staff",
        )

    student = authorize_student_performance_read(db=db, user=current_user, student_id=student_id)
    verified_school_id = int(student["school_id"])

    parsed_start = _parse_optional_iso_date(start_date, "start_date")
    parsed_end = _parse_optional_iso_date(end_date, "end_date")
    cfg = load_homework_analytics_config()

    try:
        return generate_teacher_homework_view(
            student_id=student_id,
            start_date=parsed_start,
            end_date=parsed_end,
            school_id=verified_school_id,
            db=db,
            config=cfg,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to generate teacher homework view (student_id=%s, school_id=%s)",
            student_id,
            verified_school_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to generate teacher homework analytical view",
        )
