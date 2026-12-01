"""REST API endpoints for the Monthly Teacher Performance Scoring System."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import load_teacher_scoring_config
from app.database.connection import SessionLocal, get_db
from app.dependencies.auth import (
    AuthenticatedUser,
    authorize_school_recalculation,
    authorize_school_teacher_performance_read,
    authorize_teacher_performance_read,
    get_current_user,
)
from app.schemas.student_performance import normalize_score_month
from app.schemas.teacher_performance import (
    RecalculateTeacherScoresRequest,
    RecalculateTeacherScoresResponse,
    SchoolTeacherPerformanceListResponse,
    TeacherPerformanceDetailData,
    TeacherPerformanceDetailResponse,
    TeacherPerformanceHistoryResponse,
    TeacherSchoolGenerationSummary,
    TeacherSortByOption,
    TeacherSortOrderOption,
)
from app.services.performance_scoring.scheduler import (
    _create_job_run_record,
    _finalize_job_run_record,
    distributed_job_lock,
)
from app.services.performance_scoring.snapshot_service import (
    SchoolInactiveError,
    SchoolNotFoundError,
)
from app.services.teacher_performance_scoring.snapshot_service import (
    generate_school_teacher_scores,
    get_school_teacher_scores,
    get_teacher_performance_history,
    get_teacher_performance_score,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1",
    tags=["Teacher Performance Scoring"],
)


@router.get(
    "/schools/{school_id}/teacher-performance",
    response_model=SchoolTeacherPerformanceListResponse,
    summary="List paginated teacher performance scores for a school",
)
def list_school_teacher_performance(
    school_id: int = Path(..., gt=0, description="Target school ID"),
    score_month: Optional[str] = Query(
        default=None,
        description="Snapshot month (YYYY-MM or YYYY-MM-DD). Defaults to latest available snapshot.",
    ),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional academic year filter.",
    ),
    class_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter for teachers assigned to a specific class.",
    ),
    subject_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter for teachers assigned to a specific subject.",
    ),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)."),
    page_size: int = Query(default=20, ge=1, le=100, description="Records per page (max 100)."),
    search: Optional[str] = Query(
        default=None,
        max_length=120,
        description="Optional search by teacher name or email.",
    ),
    sort_by: TeacherSortByOption = Query(
        default="overall_score",
        description="Validated sort column.",
    ),
    sort_order: TeacherSortOrderOption = Query(
        default="desc",
        description="Sort direction: asc or desc.",
    ),
    calculation_status: Optional[str] = Query(
        default=None,
        max_length=30,
        description="Optional status filter (completed, insufficient_data, failed).",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SchoolTeacherPerformanceListResponse:
    authorize_school_teacher_performance_read(
        db=db,
        user=current_user,
        school_id=school_id,
    )

    parsed_month = None
    if score_month is not None and score_month.strip():
        try:
            parsed_month = normalize_score_month(score_month)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid score_month: {exc}",
            )

    try:
        payload = get_school_teacher_scores(
            db=db,
            school_id=school_id,
            score_month=parsed_month,
            academic_year=academic_year,
            class_id=class_id,
            subject_id=subject_id,
            page=page,
            page_size=page_size,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            calculation_status=calculation_status,
        )
        return SchoolTeacherPerformanceListResponse(**payload)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to fetch school teacher performance scores (school_id=%s)", school_id
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve school teacher performance scores",
        )


@router.get(
    "/teachers/{teacher_id}/performance-score",
    response_model=TeacherPerformanceDetailResponse,
    summary="Retrieve saved monthly performance score, dashboard breakdown, and audit details for one teacher",
)
def get_individual_teacher_performance_score(
    teacher_id: int = Path(..., gt=0, description="Canonical teacher user ID (`users.id`)"),
    score_month: Optional[str] = Query(
        default=None,
        description="Snapshot month (YYYY-MM or YYYY-MM-DD). Defaults to latest available snapshot.",
    ),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional academic year filter.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TeacherPerformanceDetailResponse:
    authorize_teacher_performance_read(
        db=db,
        user=current_user,
        teacher_id=teacher_id,
    )

    parsed_month = None
    if score_month is not None and score_month.strip():
        try:
            parsed_month = normalize_score_month(score_month)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid score_month: {exc}",
            )

    try:
        detail = get_teacher_performance_score(
            db=db,
            teacher_id=teacher_id,
            score_month=parsed_month,
            academic_year=academic_year,
        )
        return TeacherPerformanceDetailResponse(
            success=True,
            data=TeacherPerformanceDetailData(**detail),
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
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
            "Failed to fetch teacher performance score (teacher_id=%s)", teacher_id
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve teacher performance score",
        )


@router.get(
    "/teachers/{teacher_id}/performance-history",
    response_model=TeacherPerformanceHistoryResponse,
    summary="Retrieve monthly performance history and score trends for one teacher",
)
def get_individual_teacher_performance_history(
    teacher_id: int = Path(..., gt=0, description="Canonical teacher user ID (`users.id`)"),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional academic year filter.",
    ),
    limit: int = Query(
        default=24,
        ge=1,
        le=120,
        description="Maximum number of monthly snapshots to return.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TeacherPerformanceHistoryResponse:
    authorize_teacher_performance_read(
        db=db,
        user=current_user,
        teacher_id=teacher_id,
    )

    try:
        payload = get_teacher_performance_history(
            db=db,
            teacher_id=teacher_id,
            academic_year=academic_year,
            limit=limit,
        )
        return TeacherPerformanceHistoryResponse(success=True, **payload)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to fetch teacher performance history (teacher_id=%s)", teacher_id
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve teacher performance history",
        )


@router.post(
    "/schools/{school_id}/teacher-performance/recalculate",
    response_model=RecalculateTeacherScoresResponse,
    summary="Manually calculate or recalculate monthly teacher performance scores for a school",
)
def recalculate_school_teacher_performance(
    payload: RecalculateTeacherScoresRequest,
    school_id: int = Path(..., gt=0, description="Target school ID"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RecalculateTeacherScoresResponse:
    authorize_school_recalculation(user=current_user, school_id=school_id)

    cfg = load_teacher_scoring_config()
    lock_key = f"acadobs:school_teacher_perf:{school_id}:{payload.score_month.isoformat()}"
    bind = db.get_bind()

    def _lock_session_factory() -> Session:
        if bind is not None and bind is not SessionLocal.kw.get("bind"):
            return Session(bind=bind)
        return SessionLocal()

    with distributed_job_lock(
        session_factory=_lock_session_factory,
        lock_name=lock_key,
        timeout_seconds=cfg.scheduler_lock_timeout_seconds,
    ) as acquired:
        if not acquired:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"A teacher performance score calculation for school_id={school_id} and "
                    f"score_month={payload.score_month.isoformat()} is already running."
                ),
            )

        run_id = _create_job_run_record(
            session_factory=_lock_session_factory,
            job_key=lock_key,
            score_month=payload.score_month,
            trigger_type="manual",
            school_id=school_id,
            triggered_by_user_id=current_user.user_id,
            status="running",
        )

        try:
            summary = generate_school_teacher_scores(
                db=db,
                school_id=school_id,
                score_month=payload.score_month,
                force_recalculate=payload.force_recalculate,
                teacher_ids=payload.teacher_ids,
                config=cfg,
            )
            final_status = (
                "partial_failure" if summary["failed_teachers"] > 0 else "completed"
            )
            _finalize_job_run_record(
                session_factory=_lock_session_factory,
                run_id=run_id,
                status=final_status,
                summary=summary,
            )
            return RecalculateTeacherScoresResponse(
                success=True,
                message="Monthly teacher performance scores generated successfully",
                summary=TeacherSchoolGenerationSummary(**summary),
            )
        except SchoolNotFoundError as exc:
            db.rollback()
            _finalize_job_run_record(
                session_factory=_lock_session_factory,
                run_id=run_id,
                status="failed",
                error_message=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            )
        except SchoolInactiveError as exc:
            db.rollback()
            _finalize_job_run_record(
                session_factory=_lock_session_factory,
                run_id=run_id,
                status="failed",
                error_message=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            )
        except ValueError as exc:
            db.rollback()
            _finalize_job_run_record(
                session_factory=_lock_session_factory,
                run_id=run_id,
                status="failed",
                error_message=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            )
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            logger.exception(
                "Manual teacher score recalculation failed for school_id=%s score_month=%s",
                school_id,
                payload.score_month,
            )
            _finalize_job_run_record(
                session_factory=_lock_session_factory,
                run_id=run_id,
                status="failed",
                error_message=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to recalculate school teacher performance scores",
            )
