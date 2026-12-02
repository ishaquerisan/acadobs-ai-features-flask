"""REST API endpoints and Dashboard view for Student Subject-Wise Next Exam Mark Prediction.

All predictions are computed on demand from live Acadobs tables without persisting
prediction rows in the database.

Endpoints:
- GET /api/v1/students/{student_id}/next-exam-predictions
- GET /api/v1/students/{student_id}/subjects/{subject_id}/next-exam-prediction
- GET /api/v1/classes/{class_id}/next-exam-predictions?subject_id={subject_id}
- GET /dashboard/next-exam-predictions
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path as FsPath
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.config.next_exam_prediction_config import load_next_exam_prediction_config
from app.database.connection import get_db
from app.dependencies.auth import (
    AuthenticatedUser,
    authorize_class_predictions_read,
    authorize_student_performance_read,
    get_current_user,
)
from app.services.next_exam_prediction.prediction_service import (
    ClassNotFoundError,
    StudentNotFoundError,
    get_class_next_exam_predictions,
    get_student_all_subject_predictions,
    get_student_subject_prediction_detail,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Next Exam Mark Prediction"])

_DASHBOARD_TEMPLATE_PATH = (
    FsPath(__file__).resolve().parent.parent / "templates" / "next_exam_predictions_dashboard.html"
)


@router.get(
    "/api/v1/students/{student_id}/next-exam-predictions",
    summary="Calculate and return subject-wise estimated next exam mark predictions for a student",
)
def list_student_next_exam_predictions(
    student_id: int = Path(..., gt=0, description="Canonical student ID (`students.id`)"),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional academic year filter (e.g., 2026-27).",
    ),
    target_max_marks: Optional[float] = Query(
        default=None,
        gt=0,
        le=1000,
        description="Optional next examination maximum marks for scaling predicted_marks.",
    ),
    as_of_date: Optional[date] = Query(
        default=None,
        description="Optional cutoff date (YYYY-MM-DD) to exclude assessments/homework after this date.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    student = authorize_student_performance_read(db=db, user=current_user, student_id=student_id)
    verified_school_id = int(student["school_id"])
    cfg = load_next_exam_prediction_config()

    try:
        return get_student_all_subject_predictions(
            db=db,
            student_id=student_id,
            school_id=verified_school_id,
            academic_year=academic_year,
            target_max_marks=target_max_marks,
            as_of_date=as_of_date,
            config=cfg,
        )
    except StudentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to calculate student next-exam predictions (student_id=%s)", student_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to calculate student next exam predictions",
        )


@router.get(
    "/api/v1/students/{student_id}/subjects/{subject_id}/next-exam-prediction",
    summary="Calculate and return detailed next exam mark prediction and breakdown for one subject",
)
def get_student_subject_next_exam_prediction(
    student_id: int = Path(..., gt=0, description="Canonical student ID (`students.id`)"),
    subject_id: int = Path(..., gt=0, description="Canonical subject ID (`subjects.id`)"),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional academic year filter.",
    ),
    target_max_marks: Optional[float] = Query(
        default=None,
        gt=0,
        le=1000,
        description="Optional next examination maximum marks for scaling predicted_marks.",
    ),
    as_of_date: Optional[date] = Query(
        default=None,
        description="Optional cutoff date (YYYY-MM-DD) to exclude assessments/homework after this date.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    student = authorize_student_performance_read(db=db, user=current_user, student_id=student_id)
    verified_school_id = int(student["school_id"])
    cfg = load_next_exam_prediction_config()

    try:
        return get_student_subject_prediction_detail(
            db=db,
            student_id=student_id,
            subject_id=subject_id,
            school_id=verified_school_id,
            academic_year=academic_year,
            target_max_marks=target_max_marks,
            as_of_date=as_of_date,
            config=cfg,
        )
    except StudentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to calculate subject next-exam prediction (student_id=%s, subject_id=%s)",
            student_id,
            subject_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to calculate subject next exam prediction",
        )


@router.get(
    "/api/v1/classes/{class_id}/next-exam-predictions",
    summary="Calculate and return paginated class-wise next exam mark predictions for a specific subject",
)
def list_class_next_exam_predictions(
    class_id: int = Path(..., gt=0, description="Canonical class ID (`classes.id`)"),
    subject_id: int = Query(
        ...,
        gt=0,
        description="Required subject ID (`subjects.id`) to keep real-time class computation fast.",
    ),
    academic_year: Optional[str] = Query(default=None, max_length=255),
    progress_status: Optional[
        Literal["improving", "stable", "declining", "insufficient_data"]
    ] = Query(default=None),
    confidence_level: Optional[Literal["high", "medium", "low"]] = Query(default=None),
    search: Optional[str] = Query(
        default=None,
        max_length=120,
        description="Search by student full_name, reg_no, or roll_number.",
    ),
    target_max_marks: Optional[float] = Query(
        default=None,
        gt=0,
        le=1000,
        description="Optional next examination maximum marks for scaling predicted_marks.",
    ),
    as_of_date: Optional[date] = Query(
        default=None,
        description="Optional cutoff date (YYYY-MM-DD).",
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    class_row = authorize_class_predictions_read(db=db, user=current_user, class_id=class_id)
    verified_school_id = int(class_row["school_id"])
    cfg = load_next_exam_prediction_config()

    try:
        return get_class_next_exam_predictions(
            db=db,
            class_id=class_id,
            school_id=verified_school_id,
            subject_id=subject_id,
            academic_year=academic_year,
            progress_status=progress_status,
            confidence_level=confidence_level,
            search=search,
            target_max_marks=target_max_marks,
            as_of_date=as_of_date,
            page=page,
            page_size=page_size,
            config=cfg,
        )
    except ClassNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to calculate class next-exam predictions (class_id=%s, subject_id=%s)",
            class_id,
            subject_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to calculate class next exam predictions",
        )


@router.get(
    "/dashboard/next-exam-predictions",
    response_class=HTMLResponse,
    summary="Interactive dashboard for Student & Class Next Exam Mark Predictions",
)
def next_exam_predictions_dashboard() -> HTMLResponse:
    """Serve the interactive Student & Class Estimated Next Exam Marks dashboard."""
    if not _DASHBOARD_TEMPLATE_PATH.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dashboard template not found",
        )
    return HTMLResponse(content=_DASHBOARD_TEMPLATE_PATH.read_text(encoding="utf-8"))
