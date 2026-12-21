"""
Comprehensive Unit & Integration Test Suite for Monthly Teacher Performance Scoring System.

Covers all 21 mandatory verification scenarios plus anti-manipulation & scheduler checks:
 1. Correct teacher identification using users.id (active role='teacher' only).
 2. Correct school isolation.
 3. Correct weightage calculation (25/15/5/10/10/10/10/10/5).
 4. Correct normalization of component scores (0-100) and sub-metrics.
 5. Missing and unavailable component handling + proportional weight normalization.
 6. Duty completion before deadline (100).
 7. Duty completion after deadline (70, plus updatedAt fallback flagging).
 8. Overdue pending duties (0).
 9. Exclusion of duties not yet due (pending/in_progress before deadline).
10. Exclusion of deleted duties and deleted duty assignments.
11. Correct use of duty_assignments.staff_id.
12. No teacher credit through duties.recorded_by.
13. Achievement attribution through achievements.recorded_by (no admin credit).
14. Class-level achievement counting (class_id and level='class').
15. Achievement counted only once per teacher regardless of linked student count.
16. Exclusion of deleted achievements.
17. Monthly snapshot creation & historical preservation across months.
18. Duplicate prevention during recalculation (idempotent UPSERT).
19. Ranking and tied scores (competition ranking 1, 2, 2, 4).
20. Insufficient-data handling (overall_score=None, rank=None).
21. API authorization, school isolation, filtering, search, pagination, sorting, and history.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.database.connection import get_db
from app.models import Base
from app.routers.teacher_performance import router as teacher_router
from app.services.teacher_performance_scoring.academic_scoring import (
    TeacherAcademicResult,
    calculate_teacher_academic_score,
)
from app.services.teacher_performance_scoring.achievement_scoring import (
    TeacherAchievementResult,
    calculate_teacher_achievement_score,
)
from app.services.teacher_performance_scoring.app_engagement_scoring import (
    TeacherAppEngagementResult,
    calculate_teacher_app_engagement_score,
)
from app.services.teacher_performance_scoring.attendance_scoring import (
    TeacherAttendanceMgmtResult,
    calculate_teacher_attendance_mgmt_score,
)
from app.services.teacher_performance_scoring.common import TeacherAssignmentContext
from app.services.teacher_performance_scoring.duty_scoring import (
    TeacherDutyResult,
    calculate_teacher_duty_score,
)
from app.services.teacher_performance_scoring.homework_scoring import (
    TeacherHomeworkResult,
    calculate_teacher_homework_score,
)
from app.services.teacher_performance_scoring.parent_communication_scoring import (
    TeacherParentCommResult,
    calculate_teacher_parent_comm_score,
)
from app.services.teacher_performance_scoring.professional_attendance_scoring import (
    TeacherProfessionalAttendanceResult,
    calculate_teacher_professional_attendance_score,
)
from app.services.teacher_performance_scoring.scoring_calculator import (
    ComputedTeacherScore,
    assign_school_competition_ranks,
    combine_teacher_components,
)
from app.services.teacher_performance_scoring.snapshot_service import (
    generate_school_teacher_scores,
    get_school_teacher_scores,
    get_teacher_performance_history,
    get_teacher_performance_score,
)
from app.services.teacher_performance_scoring.student_progress_scoring import (
    TeacherStudentProgressResult,
    calculate_teacher_student_progress_score,
)

TEST_JWT_SECRET = "unit-test-acadobs-teacher-jwt-secret"


def _make_hs256_jwt(payload: dict, secret: str = TEST_JWT_SECRET) -> str:
    header = {"alg": "HS256", "typ": "JWT"}

    def _b64(data: dict) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    h = _b64(header)
    p = _b64(payload)
    sig = hmac.new(secret.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    s = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{h}.{p}.{s}"


def _create_teacher_test_schema(engine) -> None:
    ddl_statements = [
        """
        CREATE TABLE schools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(255) NOT NULL,
            education_year_start DATE NULL,
            attendance_count INTEGER DEFAULT 2,
            teacher_check_in_time TIME NULL,
            status VARCHAR(20) DEFAULT 'active',
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(255) NOT NULL,
            email VARCHAR(255),
            phone VARCHAR(50),
            password VARCHAR(255),
            school_id INTEGER NOT NULL,
            role VARCHAR(30) NOT NULL,
            status VARCHAR(20) DEFAULT 'active',
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            refresh_token VARCHAR(500) NOT NULL,
            expires_at DATETIME NOT NULL
        )
        """,
        """
        CREATE TABLE classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL,
            division VARCHAR(20) NOT NULL,
            classname VARCHAR(255) NOT NULL,
            school_id INTEGER NULL,
            special BOOLEAN DEFAULT 0,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_name VARCHAR(255) NOT NULL,
            school_id INTEGER NULL,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE staffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role VARCHAR(20) NOT NULL,
            class_id INTEGER NULL,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE staff_subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            staff_id INTEGER NOT NULL,
            subject_id INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE staff_permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL UNIQUE,
            teachers BOOLEAN DEFAULT 0,
            students BOOLEAN DEFAULT 0,
            reports BOOLEAN DEFAULT 0,
            aiAnalytics BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE timetables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            class_id INTEGER NOT NULL,
            day_of_week INTEGER NOT NULL,
            period_number INTEGER NOT NULL,
            subject_id INTEGER NOT NULL,
            staff_id INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            guardian_id INTEGER NOT NULL,
            reg_no VARCHAR(100),
            roll_number INTEGER,
            full_name VARCHAR(255) NOT NULL,
            class_id INTEGER,
            status VARCHAR(20) DEFAULT 'active',
            alumni BOOLEAN DEFAULT 0,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE special_class_students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            class_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE exams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            exam_name VARCHAR(255) NOT NULL,
            education_year VARCHAR(255) NOT NULL,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE exam_timetables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            exam_id INTEGER NOT NULL,
            subject_id INTEGER NOT NULL,
            title VARCHAR(255) NOT NULL,
            standard INTEGER NOT NULL,
            exam_date DATE NOT NULL,
            status VARCHAR(20) DEFAULT 'scheduled',
            recorded_by INTEGER NULL,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE internal_marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            class_id INTEGER,
            subject_id INTEGER,
            internal_name VARCHAR(255),
            max_marks DECIMAL(5,2),
            date DATE,
            recorded_by INTEGER NULL,
            exam_id INTEGER NULL,
            createdAt DATETIME,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            internal_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            marks_obtained DECIMAL(5,2),
            status VARCHAR(20) DEFAULT 'present'
        )
        """,
        """
        CREATE TABLE homeworks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            teacher_id INTEGER,
            class_id INTEGER,
            subject_id INTEGER,
            title VARCHAR(255),
            due_date DATE,
            type VARCHAR(20),
            createdAt DATETIME,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE homework_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            homework_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            remarks VARCHAR(255),
            points INTEGER DEFAULT 0,
            solved_file VARCHAR(255),
            is_seen BOOLEAN DEFAULT 0,
            createdAt DATETIME,
            updatedAt DATETIME
        )
        """,
        """
        CREATE TABLE attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            teacher_id INTEGER NULL,
            class_id INTEGER NOT NULL,
            subject_id INTEGER NULL,
            period INTEGER NOT NULL,
            date DATE NOT NULL,
            createdAt DATETIME,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE attendance_marked (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            status VARCHAR(20) NOT NULL
        )
        """,
        """
        CREATE TABLE staff_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            staff_id INTEGER NOT NULL,
            date DATE NOT NULL,
            status VARCHAR(20) DEFAULT 'Present',
            check_in_time DATETIME NULL,
            check_out_time DATETIME NULL,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE leave_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            student_id INTEGER NULL,
            role VARCHAR(20) DEFAULT 'teacher',
            leave_duration VARCHAR(20) DEFAULT 'full',
            half_section VARCHAR(20) NULL,
            from_date DATE NOT NULL,
            to_date DATE NOT NULL,
            status VARCHAR(20) DEFAULT 'pending',
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE competencies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NULL,
            title VARCHAR(255) NOT NULL,
            status BOOLEAN DEFAULT 1
        )
        """,
        """
        CREATE TABLE competency_indicators (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            competency_id INTEGER NOT NULL,
            title VARCHAR(255) NOT NULL,
            status BOOLEAN DEFAULT 1
        )
        """,
        """
        CREATE TABLE student_competency_assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            exam_id INTEGER NOT NULL,
            competency_id INTEGER NOT NULL,
            indicator_id INTEGER NOT NULL,
            rating VARCHAR(10) NOT NULL,
            remarks TEXT NULL,
            recorded_by INTEGER NOT NULL,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE co_scholastic_areas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NULL,
            name VARCHAR(255) NOT NULL,
            status BOOLEAN DEFAULT 1
        )
        """,
        """
        CREATE TABLE student_co_scholastic_assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            exam_id INTEGER NOT NULL,
            area_id INTEGER NOT NULL,
            grade VARCHAR(10),
            score DECIMAL(5,2),
            remarks TEXT NULL,
            recorded_by INTEGER NOT NULL,
            assessed_at DATE NULL,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user1_id INTEGER NOT NULL,
            user2_id INTEGER NOT NULL,
            last_message TEXT
        )
        """,
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            student_id INTEGER NULL,
            message TEXT,
            mediaUrl VARCHAR(255),
            status VARCHAR(20) DEFAULT 'sent',
            type VARCHAR(50) DEFAULT 'msg',
            trash BOOLEAN DEFAULT 0,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE parent_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            note_title VARCHAR(255) NOT NULL,
            note_content TEXT NOT NULL,
            note_attachment VARCHAR(255),
            recorded_by INTEGER NOT NULL,
            trash BOOLEAN DEFAULT 0,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE parent_note_students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parentnote_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            trash BOOLEAN DEFAULT 0,
            is_seen BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE duties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            title VARCHAR(255) NOT NULL,
            description TEXT,
            start_date DATE,
            deadline DATE,
            recorded_by INTEGER,
            trash BOOLEAN DEFAULT 0
        )
        """,
        """
        CREATE TABLE duty_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER NOT NULL,
            duty_id INTEGER NOT NULL,
            status VARCHAR(30) DEFAULT 'pending',
            completed_at DATETIME NULL,
            remarks TEXT,
            trash BOOLEAN DEFAULT 0,
            createdAt DATETIME,
            updatedAt DATETIME
        )
        """,
        """
        CREATE TABLE achievements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            class_id INTEGER NULL,
            title VARCHAR(255) NOT NULL,
            description TEXT,
            category VARCHAR(50),
            level VARCHAR(50),
            date DATE NOT NULL,
            awarding_body VARCHAR(255),
            recorded_by INTEGER,
            trash BOOLEAN DEFAULT 0,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE student_achievement (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            achievement_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            status VARCHAR(50) NOT NULL,
            proof_document VARCHAR(255),
            remarks TEXT,
            trash BOOLEAN DEFAULT 0
        )
        """,
    ]
    with engine.begin() as conn:
        for ddl in ddl_statements:
            conn.execute(text(ddl))
    Base.metadata.create_all(bind=engine)


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_teacher_test_schema(engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def api_client(db_session, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    test_app = FastAPI()
    test_app.include_router(teacher_router)

    def _override_get_db():
        yield db_session

    test_app.dependency_overrides[get_db] = _override_get_db
    with TestClient(test_app) as client:
        yield client


# ===========================================================================
# UNIT TESTS: DUTY SCORING (Requirements 6, 7, 8, 9, 10, 11, 12)
# ===========================================================================


def test_duty_scoring_before_after_overdue_excluded_and_fallback():
    """Tests 6, 7, 8, 9: Duty on-time (100), late (70), overdue (0), pending-not-due (excluded)."""
    cfg = TeacherScoringConfig()
    rows = [
        # Completed on or before deadline -> 100
        {
            "assignment_id": 1,
            "duty_id": 10,
            "title": "Exam Invigilation",
            "status": "completed",
            "deadline": date(2026, 10, 15),
            "completed_at": datetime(2026, 10, 14, 16, 0),
            "updated_at": datetime(2026, 10, 20, 10, 0),
        },
        # Completed after deadline (using historical updatedAt fallback!) -> 70
        {
            "assignment_id": 2,
            "duty_id": 11,
            "title": "Sports Report",
            "status": "completed",
            "deadline": date(2026, 10, 10),
            "completed_at": None,
            "updated_at": datetime(2026, 10, 12, 9, 30),
        },
        # Pending after deadline relative to reference_date -> 0 (overdue)
        {
            "assignment_id": 3,
            "duty_id": 12,
            "title": "Lab Audit",
            "status": "pending",
            "deadline": date(2026, 10, 18),
            "completed_at": None,
            "updated_at": datetime(2026, 10, 5, 8, 0),
        },
        # In progress BEFORE deadline (reference_date=2026-10-20 < deadline=2026-10-25) -> Excluded!
        {
            "assignment_id": 4,
            "duty_id": 13,
            "title": "Annual Day Prep",
            "status": "in_progress",
            "deadline": date(2026, 10, 25),
            "completed_at": None,
            "updated_at": datetime(2026, 10, 19, 8, 0),
        },
    ]

    result = calculate_teacher_duty_score(
        assignment_rows=rows,
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        reference_date=date(2026, 10, 20),
        config=cfg,
    )
    assert result.available is True
    assert result.eligible_count == 3
    assert result.completed_count == 2
    assert result.on_time_count == 1
    assert result.late_count == 1
    assert result.overdue_count == 1
    assert result.pending_excluded_count == 1
    assert result.fallback_timing_count == 1
    # (100 + 70 + 0) / 3 = 56.6667
    assert result.score == pytest.approx(56.6667, abs=0.01)


def test_duty_attribution_ignores_recorded_by_and_excludes_trashed(db_session):
    """Tests 10, 11, 12: Duty uses duty_assignments.staff_id, never duties.recorded_by, excludes trash."""
    db_session.execute(
        text("INSERT INTO schools (id, name, education_year_start, status, trash) VALUES (1, 'S1', '2026-04-01', 'active', 0)")
    )
    db_session.execute(
        text(
            """
            INSERT INTO users (id, name, phone, password, school_id, role, status, trash) VALUES
            (1, 'Admin User', '111', 'x', 1, 'admin', 'active', 0),
            (2, 'Teacher A', '222', 'x', 1, 'teacher', 'active', 0),
            (3, 'Teacher B', '333', 'x', 1, 'teacher', 'active', 0)
            """
        )
    )
    # Teacher B created duty 1 (recorded_by=3) but it was assigned to Teacher A (staff_id=2)
    # Duty 2 is trashed; Duty 3 assignment is trashed
    db_session.execute(
        text(
            """
            INSERT INTO duties (id, school_id, title, deadline, recorded_by, trash) VALUES
            (1, 1, 'Active Duty', '2026-10-15', 3, 0),
            (2, 1, 'Deleted Duty', '2026-10-15', 1, 1),
            (3, 1, 'Deleted Assign Duty', '2026-10-15', 1, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO duty_assignments (id, staff_id, duty_id, status, completed_at, trash) VALUES
            (1, 2, 1, 'completed', '2026-10-14 12:00:00', 0),
            (2, 2, 2, 'pending', NULL, 0),
            (3, 2, 3, 'pending', NULL, 1)
            """
        )
    )
    db_session.commit()

    from app.services.teacher_performance_scoring.common import fetch_teacher_contexts
    from app.services.teacher_performance_scoring.duty_scoring import (
        fetch_and_calculate_teacher_duty_scores,
    )

    contexts = fetch_teacher_contexts(
        db_session, 1, [{"id": 2, "name": "Teacher A"}, {"id": 3, "name": "Teacher B"}]
    )
    duty_map = fetch_and_calculate_teacher_duty_scores(
        db_session,
        1,
        contexts,
        date(2026, 10, 1),
        date(2026, 10, 31),
        TeacherScoringConfig(),
        reference_date=date(2026, 11, 1),
    )

    # Teacher A gets 100 from Duty 1 only (trashed Duty 2 and trashed Assignment 3 excluded)
    assert duty_map[2].available is True
    assert duty_map[2].eligible_count == 1
    assert duty_map[2].score == pytest.approx(100.0)
    # Teacher B (who was only duties.recorded_by, not staff_id) gets NO credit and NO duties
    assert duty_map[3].available is False
    assert duty_map[3].score is None


# ===========================================================================
# UNIT TESTS: ACHIEVEMENT RECORDING (Requirements 13, 14, 15, 16)
# ===========================================================================


def test_achievement_counted_once_class_level_no_admin_and_no_trash(db_session):
    """Tests 13, 14, 15, 16: recorded_by attribution, single count per achievement, class-level, trash excluded."""
    db_session.execute(
        text("INSERT INTO schools (id, name, education_year_start, status, trash) VALUES (1, 'S1', '2026-04-01', 'active', 0)")
    )
    db_session.execute(
        text("INSERT INTO classes (id, year, division, classname, school_id, trash) VALUES (10, 10, 'A', '10 A', 1, 0)")
    )
    db_session.execute(
        text(
            """
            INSERT INTO users (id, name, phone, password, school_id, role, status, trash) VALUES
            (1, 'Admin', '100', 'x', 1, 'admin', 'active', 0),
            (2, 'Teacher One', '101', 'x', 1, 'teacher', 'active', 0),
            (3, 'Teacher ManyStudents', '102', 'x', 1, 'teacher', 'active', 0),
            (4, 'Guardian', '103', 'x', 1, 'guardian', 'active', 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO students (id, school_id, guardian_id, roll_number, full_name, class_id, status, trash) VALUES
            (101, 1, 4, 1, 'S1', 10, 'active', 0),
            (102, 1, 4, 2, 'S2', 10, 'active', 0),
            (103, 1, 4, 3, 'S3', 10, 'active', 0)
            """
        )
    )
    # Teacher 2 records a direct class-level achievement (class_id=10, 0 student rows)
    # Teacher 3 records 1 achievement with 3 linked students -> STILL counts once with same quality!
    # Admin (id=1) records an achievement -> NOT credited to any teacher!
    # Trashed achievement by Teacher 2 -> excluded!
    db_session.execute(
        text(
            """
            INSERT INTO achievements (id, school_id, class_id, title, description, category, level, date, awarding_body, recorded_by, trash) VALUES
            (1, 1, 10, 'Best Clean Classroom', 'Awarded to Class 10A for monthly excellence', 'other', 'class', '2026-10-12', 'Principal', 2, 0),
            (2, 1, NULL, 'Science Fair Team', 'Regional science exhibition team project winner', 'academic', 'district', '2026-10-15', 'District Edu Board', 3, 0),
            (3, 1, NULL, 'Admin Annual Award', 'Created by admin only', 'academic', 'school', '2026-10-16', 'School', 1, 0),
            (4, 1, 10, 'Deleted Achievement', 'Should be ignored', 'sports', 'class', '2026-10-17', 'School', 2, 1)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO student_achievement (id, achievement_id, student_id, status, proof_document, trash) VALUES
            (1, 2, 101, '1st prize', 'cert1.pdf', 0),
            (2, 2, 102, '1st prize', 'cert2.pdf', 0),
            (3, 2, 103, '1st prize', 'cert3.pdf', 0)
            """
        )
    )
    db_session.commit()

    from app.services.teacher_performance_scoring.achievement_scoring import (
        fetch_and_calculate_teacher_achievement_scores,
    )
    from app.services.teacher_performance_scoring.common import fetch_teacher_contexts

    contexts = fetch_teacher_contexts(
        db_session, 1, [{"id": 2, "name": "T1"}, {"id": 3, "name": "T2"}]
    )
    ach_map = fetch_and_calculate_teacher_achievement_scores(
        db_session, 1, contexts, date(2026, 10, 1), date(2026, 10, 31), TeacherScoringConfig()
    )

    assert ach_map[2].available is True
    assert ach_map[2].achievement_count == 1
    assert ach_map[2].class_level_count == 1
    assert ach_map[2].score == pytest.approx(100.0)

    # 3 linked students still yields achievement_count == 1 and capped quality 100.0 (not 300!)
    assert ach_map[3].available is True
    assert ach_map[3].achievement_count == 1
    assert ach_map[3].score == pytest.approx(100.0)


# ===========================================================================
# UNIT TESTS: HOMEWORK, ATTENDANCE, COMM, PROF ATTENDANCE, WEIGHTS, RANKING
# ===========================================================================


def test_homework_ignores_is_seen_and_deduplicates():
    """Test 4: is_seen=1 never counts as review/completion; duplicate homework posts deduplicated."""
    cfg = TeacherScoringConfig()
    ctx = TeacherAssignmentContext(
        teacher_id=10,
        school_id=1,
        name="T10",
        homeroom_class_id=5,
        timetable_class_subjects={(5, 1)},
    )
    hw_rows = [
        {
            "homework_id": 1,
            "class_id": 5,
            "subject_id": 1,
            "title": "Algebra Sheet",
            "due_date": date(2026, 10, 10),
            "homework_type": "online",
            "created_at": datetime(2026, 10, 8, 9, 0),
        },
        # Duplicate identical homework post -> deduplicated
        {
            "homework_id": 2,
            "class_id": 5,
            "subject_id": 1,
            "title": "Algebra Sheet",
            "due_date": date(2026, 10, 10),
            "homework_type": "online",
            "created_at": datetime(2026, 10, 8, 9, 5),
        },
    ]
    assignments = {
        2: [
            # Student 1 submitted file, NOT reviewed (points=0, remarks=None, is_seen=1!)
            {"assignment_id": 11, "student_id": 1, "student_class_id": 5, "points": 0, "remarks": None, "solved_file": "ans1.pdf", "is_seen": 1},
            # Student 2 submitted file, reviewed (points=4)
            {"assignment_id": 12, "student_id": 2, "student_class_id": 5, "points": 4, "remarks": "Good", "solved_file": "ans2.pdf", "is_seen": 1},
        ]
    }

    res = calculate_teacher_homework_score(hw_rows, assignments, {5: 2}, ctx, cfg)
    assert res.available is True
    assert res.homework_count == 1
    assert res.targeting_score == pytest.approx(100.0)
    assert res.timeliness_score == pytest.approx(100.0)
    assert res.review_score == pytest.approx(50.0)  # 1 of 2 submissions reviewed
    assert res.alignment_score == pytest.approx(100.0)
    # 100*0.25 + 100*0.25 + 50*0.35 + 100*0.15 = 82.5
    assert res.score == pytest.approx(82.5, abs=0.01)


def test_parent_comm_unavailable_vs_query_response_and_prof_attendance_approved_leave():
    """Tests 4, 5: Unavailable parent comm is None; approved leave excused in prof attendance."""
    cfg = TeacherScoringConfig()
    no_comm = calculate_teacher_parent_comm_score(
        teacher_id=10,
        chat_messages=[],
        parent_notes=[],
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        config=cfg,
    )
    assert no_comm.available is False
    assert no_comm.score is None

    # Approved leave on Oct 5 excuses Absent -> 100% presence; check-in 09:05 <= 09:00+10m -> 100% punctuality
    prof_res = calculate_teacher_professional_attendance_score(
        attendance_rows=[
            {"attendance_id": 1, "date": date(2026, 10, 4), "status": "Present", "check_in_time": datetime(2026, 10, 4, 9, 5)},
            {"attendance_id": 2, "date": date(2026, 10, 5), "status": "Absent", "check_in_time": None},
            {"attendance_id": 3, "date": date(2026, 10, 6), "status": "", "check_in_time": None},
        ],
        approved_leaves=[
            {"from_date": date(2026, 10, 5), "to_date": date(2026, 10, 5), "leave_duration": "full"}
        ],
        school_check_in_time=time(9, 0),
        config=cfg,
    )
    assert prof_res.available is True
    assert prof_res.absent_count == 0
    assert prof_res.approved_leave_excused_count == 1
    assert prof_res.score == pytest.approx(100.0)


def test_weightage_normalization_insufficient_data_and_ranking():
    """Tests 3, 5, 19, 20: Exact 9-component weightage, proportional renormalization, insufficient_data, competition ranks."""
    cfg = TeacherScoringConfig()
    ctx = TeacherAssignmentContext(teacher_id=1, school_id=1, name="T1", homeroom_class_id=10)

    # All 9 available at 80 except academic=100, homework=90, attendance=60 -> verify exact formula
    full = combine_teacher_components(
        ctx=ctx,
        academic=TeacherAcademicResult(True, 100.0),
        homework=TeacherHomeworkResult(True, 90.0),
        attendance=TeacherAttendanceMgmtResult(True, 60.0),
        student_progress=TeacherStudentProgressResult(True, 80.0),
        parent_comm=TeacherParentCommResult(True, 80.0),
        prof_attendance=TeacherProfessionalAttendanceResult(True, 80.0),
        duty=TeacherDutyResult(True, 80.0),
        achievement=TeacherAchievementResult(True, 80.0),
        app_engagement=TeacherAppEngagementResult(True, 80.0),
        config=cfg,
    )
    expected = (
        100 * 0.25 + 90 * 0.15 + 60 * 0.05
        + 80 * 0.10 + 80 * 0.10 + 80 * 0.10 + 80 * 0.10 + 80 * 0.10 + 80 * 0.05
    )
    assert float(full.overall_score) == pytest.approx(expected, abs=0.01)
    assert sum(full.effective_weights["effective"].values()) == pytest.approx(1.0, abs=1e-5)

    # Missing parent_communication (10%) -> denominator 90%, remaining weights sum to 1.0
    partial = combine_teacher_components(
        ctx=ctx,
        academic=TeacherAcademicResult(True, 90.0),
        homework=TeacherHomeworkResult(True, 90.0),
        attendance=TeacherAttendanceMgmtResult(True, 90.0),
        student_progress=TeacherStudentProgressResult(True, 90.0),
        parent_comm=TeacherParentCommResult(False, None, reason="no_parent_communication_history"),
        prof_attendance=TeacherProfessionalAttendanceResult(True, 90.0),
        duty=TeacherDutyResult(True, 90.0),
        achievement=TeacherAchievementResult(True, 90.0),
        app_engagement=TeacherAppEngagementResult(True, 90.0),
        config=cfg,
    )
    assert partial.calculation_status == "completed"
    assert float(partial.overall_score) == pytest.approx(90.0, abs=0.01)
    assert partial.parent_communication_score is None
    assert sum(partial.effective_weights["effective"].values()) == pytest.approx(1.0, abs=1e-5)

    # Insufficient data (only app_engagement=0.05 < min_available_weight_threshold=0.15)
    insuff = combine_teacher_components(
        ctx=ctx,
        academic=TeacherAcademicResult(False, None),
        homework=TeacherHomeworkResult(False, None),
        attendance=TeacherAttendanceMgmtResult(False, None),
        student_progress=TeacherStudentProgressResult(False, None),
        parent_comm=TeacherParentCommResult(False, None),
        prof_attendance=TeacherProfessionalAttendanceResult(False, None),
        duty=TeacherDutyResult(False, None),
        achievement=TeacherAchievementResult(False, None),
        app_engagement=TeacherAppEngagementResult(True, 75.0),
        config=cfg,
    )
    assert insuff.calculation_status == "insufficient_data"
    assert insuff.overall_score is None

    # Competition ranking with ties & insufficient_data excluded
    def _stub(tid: int, score: str | None, status: str = "completed") -> ComputedTeacherScore:
        return ComputedTeacherScore(
            teacher_id=tid,
            school_id=1,
            comparison_group="homeroom_only",
            academic_score=None,
            homework_score=None,
            attendance_score=None,
            student_progress_score=None,
            parent_communication_score=None,
            professional_attendance_score=None,
            duty_score=None,
            achievement_score=None,
            app_engagement_score=None,
            academic_contribution=None,
            homework_contribution=None,
            attendance_contribution=None,
            student_progress_contribution=None,
            parent_communication_contribution=None,
            professional_attendance_contribution=None,
            duty_contribution=None,
            achievement_contribution=None,
            app_engagement_contribution=None,
            overall_score=Decimal(score) if score is not None else None,
            effective_weights={},
            component_availability={},
            component_details={"workload": {}},
            calculation_status=status,
        )

    ranked = [
        _stub(1, "94.00"),
        _stub(2, "87.50"),
        _stub(3, "87.50"),
        _stub(4, "72.00"),
        _stub(5, None, status="insufficient_data"),
    ]
    assign_school_competition_ranks(ranked)
    assert {r.teacher_id: r.rank_in_school for r in ranked} == {
        1: 1,
        2: 2,
        3: 2,
        4: 4,
        5: None,
    }


def test_app_engagement_does_not_reward_single_day_volume():
    """Anti-manipulation: 50 records on 1 day does not outperform consistent multi-day usage."""
    cfg = TeacherScoringConfig()
    ctx = TeacherAssignmentContext(teacher_id=1, school_id=1, name="T", homeroom_class_id=10)

    one_day = calculate_teacher_app_engagement_score(
        ctx=ctx,
        academic=TeacherAcademicResult(True, 90.0, assessment_count=50, active_dates={date(2026, 10, 5)}),
        homework=TeacherHomeworkResult(False, None),
        attendance=TeacherAttendanceMgmtResult(False, None),
        student_progress=TeacherStudentProgressResult(False, None),
        parent_comm=TeacherParentCommResult(False, None),
        duty=TeacherDutyResult(False, None),
        achievement=TeacherAchievementResult(False, None),
        school_active_days_count=10,
        config=cfg,
    )
    consistent = calculate_teacher_app_engagement_score(
        ctx=ctx,
        academic=TeacherAcademicResult(
            True,
            90.0,
            assessment_count=5,
            active_dates={date(2026, 10, d) for d in range(1, 11)},
        ),
        homework=TeacherHomeworkResult(False, None),
        attendance=TeacherAttendanceMgmtResult(False, None),
        student_progress=TeacherStudentProgressResult(False, None),
        parent_comm=TeacherParentCommResult(False, None),
        duty=TeacherDutyResult(False, None),
        achievement=TeacherAchievementResult(False, None),
        school_active_days_count=10,
        config=cfg,
    )
    assert consistent.score > one_day.score


# ===========================================================================
# INTEGRATION TESTS: SNAPSHOTS, SCHOOL ISOLATION, RANKING & APIS (Req 1,2,17-21)
# ===========================================================================


def _seed_multi_school_teacher_dataset(db_session):
    db_session.execute(
        text(
            """
            INSERT INTO schools (id, name, education_year_start, teacher_check_in_time, status, trash) VALUES
            (1, 'Alpha High', '2026-04-01', '09:00:00', 'active', 0),
            (2, 'Beta Academy', '2026-04-01', '09:00:00', 'active', 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO classes (id, year, division, classname, school_id, trash) VALUES
            (10, 10, 'A', '10 A', 1, 0),
            (11, 10, 'B', '10 B', 1, 0),
            (20, 10, 'A', '10 A', 2, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO subjects (id, subject_name, school_id, trash) VALUES
            (1, 'Mathematics', 1, 0),
            (2, 'Science', 1, 0),
            (3, 'English', 2, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO users (id, name, email, phone, password, school_id, role, status, trash) VALUES
            (1, 'Super Admin', 'sa@test.com', '100', 'x', 1, 'superadmin', 'active', 0),
            (2, 'Alpha Admin', 'a1@test.com', '101', 'x', 1, 'admin', 'active', 0),
            (3, 'Beta Admin', 'a2@test.com', '102', 'x', 2, 'admin', 'active', 0),
            (4, 'Guardian One', 'g1@test.com', '103', 'x', 1, 'guardian', 'active', 0),
            (10, 'Anita Sharma', 'anita@alpha.edu', '201', 'x', 1, 'teacher', 'active', 0),
            (11, 'Rohan Menon', 'rohan@alpha.edu', '202', 'x', 1, 'teacher', 'active', 0),
            (12, 'Idle Teacher', 'idle@alpha.edu', '203', 'x', 1, 'teacher', 'active', 0),
            (13, 'Trashed Teacher', 'del@alpha.edu', '204', 'x', 1, 'teacher', 'active', 1),
            (14, 'NonTeacher Staff', 'staff@alpha.edu', '205', 'x', 1, 'staff', 'active', 0),
            (20, 'Beta Teacher', 'bt@beta.edu', '301', 'x', 2, 'teacher', 'active', 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO staffs (id, school_id, user_id, role, class_id, trash) VALUES
            (1, 1, 10, 'teacher', 10, 0),
            (2, 1, 11, 'teacher', 11, 0),
            (3, 1, 12, 'teacher', NULL, 0),
            (4, 2, 20, 'teacher', 20, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO timetables (id, school_id, class_id, day_of_week, period_number, subject_id, staff_id) VALUES
            (1, 1, 10, 1, 1, 1, 10),
            (2, 1, 11, 1, 2, 2, 11),
            (3, 2, 20, 1, 1, 3, 20)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO students (id, school_id, guardian_id, roll_number, full_name, class_id, status, alumni, trash) VALUES
            (101, 1, 4, 1, 'Student 10A-1', 10, 'active', 0, 0),
            (102, 1, 4, 2, 'Student 10A-2', 10, 'active', 0, 0),
            (103, 1, 4, 1, 'Student 10B-1', 11, 'active', 0, 0),
            (201, 2, 3, 1, 'Student 20A-1', 20, 'active', 0, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO exams (id, school_id, exam_name, education_year, trash) VALUES
            (1, 1, 'Mid Term', '2026-2027', 0),
            (2, 2, 'Mid Term', '2026-2027', 0)
            """
        )
    )
    # October 2026 academic marks for Teachers 10, 11, and Beta Teacher 20
    db_session.execute(
        text(
            """
            INSERT INTO internal_marks (id, school_id, class_id, subject_id, internal_name, max_marks, date, recorded_by, exam_id, createdAt, trash) VALUES
            (1, 1, 10, 1, 'Oct Quiz', 25, '2026-10-10', 10, 1, '2026-10-11 10:00:00', 0),
            (2, 1, 11, 2, 'Oct Quiz', 25, '2026-10-10', 11, 1, '2026-10-11 10:00:00', 0),
            (3, 2, 20, 3, 'Oct Quiz', 25, '2026-10-10', 20, 2, '2026-10-11 10:00:00', 0),
            (4, 1, 10, 1, 'Nov Quiz', 25, '2026-11-10', 10, 1, '2026-11-11 10:00:00', 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO marks (id, internal_id, student_id, marks_obtained, status) VALUES
            (1, 1, 101, 20, 'present'),
            (2, 1, 102, 22, 'present'),
            (3, 2, 103, 18, 'present'),
            (4, 3, 201, 24, 'present'),
            (5, 4, 101, 25, 'present'),
            (6, 4, 102, 24, 'present')
            """
        )
    )
    # Duties: Teacher 10 completed on time (100), Teacher 11 overdue (0)
    db_session.execute(
        text(
            """
            INSERT INTO duties (id, school_id, title, deadline, recorded_by, trash) VALUES
            (1, 1, 'Oct Duty A', '2026-10-20', 2, 0),
            (2, 1, 'Oct Duty B', '2026-10-20', 2, 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO duty_assignments (id, staff_id, duty_id, status, completed_at, trash, updatedAt) VALUES
            (1, 10, 1, 'completed', '2026-10-18 14:00:00', 0, '2026-10-18 14:00:00'),
            (2, 11, 2, 'pending', NULL, 0, '2026-10-05 09:00:00')
            """
        )
    )
    # Teacher 10 professional attendance & parent comm in Oct 2026
    db_session.execute(
        text(
            """
            INSERT INTO staff_attendance (id, school_id, staff_id, date, status, check_in_time, trash) VALUES
            (1, 1, 10, '2026-10-10', 'Present', '2026-10-10 08:55:00', 0),
            (2, 1, 11, '2026-10-10', 'Present', '2026-10-10 08:55:00', 0)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO chats (id, user1_id, user2_id) VALUES (1, 4, 10)
            """
        )
    )
    db_session.execute(
        text(
            """
            INSERT INTO messages (id, chat_id, sender_id, receiver_id, message, type, trash, createdAt) VALUES
            (1, 1, 4, 10, 'How is my child doing?', 'msg', 0, '2026-10-12 10:00:00'),
            (2, 1, 10, 4, 'Doing great in class!', 'msg', 0, '2026-10-12 14:00:00')
            """
        )
    )
    db_session.commit()


def test_idempotent_monthly_snapshots_history_and_insufficient_data(db_session):
    """Tests 1, 2, 17, 18, 20: Teacher IDs, school isolation, idempotent UPSERT, history, insufficient_data."""
    _seed_multi_school_teacher_dataset(db_session)
    cfg = TeacherScoringConfig()

    s1 = generate_school_teacher_scores(
        db_session,
        1,
        date(2026, 10, 1),
        force_recalculate=False,
        config=cfg,
        reference_date=date(2026, 11, 1),
    )
    # Active role='teacher' users in School 1 = {10, 11, 12} (13 is trashed, 14 is role='staff', 20 is school 2)
    assert s1["total_teachers"] == 3
    assert s1["successful_teachers"] == 2
    assert s1["insufficient_data_teachers"] == 1
    assert s1["failed_teachers"] == 0

    # Rerun with force_recalculate=True -> still exact 3 rows (no duplicates!)
    s2 = generate_school_teacher_scores(
        db_session,
        1,
        date(2026, 10, 1),
        force_recalculate=True,
        config=cfg,
        reference_date=date(2026, 11, 1),
    )
    assert s2["total_teachers"] == 3
    oct_rows = db_session.execute(
        text("SELECT COUNT(*) FROM teacher_performance_scores WHERE school_id = 1 AND score_month = '2026-10-01'")
    ).scalar()
    assert oct_rows == 3

    # Idle teacher 12 -> insufficient_data, overall_score None, rank None
    t12 = get_teacher_performance_score(db_session, 12, score_month=date(2026, 10, 1))
    assert t12["calculation_status"] == "insufficient_data"
    assert t12["overall_score"] is None
    assert t12["rank_in_school"] is None

    # Teacher 10 beat Teacher 11 (duty 100 vs 0, plus parent comm 100)
    t10 = get_teacher_performance_score(db_session, 10, score_month=date(2026, 10, 1))
    t11 = get_teacher_performance_score(db_session, 11, score_month=date(2026, 10, 1))
    assert t10["rank_in_school"] == 1
    assert t11["rank_in_school"] == 2
    assert t10["overall_score"] > t11["overall_score"]

    # Generate November 2026 -> October snapshot preserved
    generate_school_teacher_scores(
        db_session,
        1,
        date(2026, 11, 1),
        force_recalculate=True,
        config=cfg,
        reference_date=date(2026, 12, 1),
    )
    history = get_teacher_performance_history(db_session, 10)
    assert len(history["history"]) == 2
    assert [h["score_month"] for h in history["history"]] == [date(2026, 10, 1), date(2026, 11, 1)]


def test_teacher_performance_api_auth_isolation_filtering_and_recalc(db_session, api_client):
    """Test 21: API authorization, school isolation, search/class/subject filters, history, selective recalc."""
    _seed_multi_school_teacher_dataset(db_session)
    cfg = TeacherScoringConfig()
    generate_school_teacher_scores(
        db_session, 1, date(2026, 10, 1), force_recalculate=True, config=cfg, reference_date=date(2026, 11, 1)
    )
    generate_school_teacher_scores(
        db_session, 2, date(2026, 10, 1), force_recalculate=True, config=cfg, reference_date=date(2026, 11, 1)
    )

    alpha_admin = _make_hs256_jwt({"user_id": 2, "role": "admin", "school_id": 1})
    beta_admin = _make_hs256_jwt({"user_id": 3, "role": "admin", "school_id": 2})
    teacher10 = _make_hs256_jwt({"user_id": 10, "role": "teacher", "school_id": 1})
    guardian = _make_hs256_jwt({"user_id": 4, "role": "guardian", "school_id": 1})

    # School isolation: Alpha admin cannot query School 2
    assert (
        api_client.get(
            "/api/v1/schools/2/teacher-performance",
            headers={"Authorization": f"Bearer {alpha_admin}"},
        ).status_code
        == 403
    )

    # Alpha admin lists School 1 with search & class filter
    resp_list = api_client.get(
        "/api/v1/schools/1/teacher-performance?score_month=2026-10-01&class_id=10&search=Anita",
        headers={"Authorization": f"Bearer {alpha_admin}"},
    )
    assert resp_list.status_code == 200
    body = resp_list.json()
    assert body["total_records"] == 1
    assert body["items"][0]["teacher_id"] == 10
    assert body["items"][0]["duty_summary"]["completed_count"] == 1

    # Subject filter
    resp_subj = api_client.get(
        "/api/v1/schools/1/teacher-performance?score_month=2026-10-01&subject_id=2",
        headers={"Authorization": f"Bearer {alpha_admin}"},
    )
    assert resp_subj.status_code == 200
    assert [i["teacher_id"] for i in resp_subj.json()["items"]] == [11]

    # Teacher 10 can view own score & history, CANNOT view Teacher 11 or School list
    assert (
        api_client.get(
            "/api/v1/teachers/10/performance-score",
            headers={"Authorization": f"Bearer {teacher10}"},
        ).status_code
        == 200
    )
    assert (
        api_client.get(
            "/api/v1/teachers/10/performance-history",
            headers={"Authorization": f"Bearer {teacher10}"},
        ).status_code
        == 200
    )
    assert (
        api_client.get(
            "/api/v1/teachers/11/performance-score",
            headers={"Authorization": f"Bearer {teacher10}"},
        ).status_code
        == 403
    )
    assert (
        api_client.get(
            "/api/v1/schools/1/teacher-performance",
            headers={"Authorization": f"Bearer {teacher10}"},
        ).status_code
        == 403
    )

    # Guardian forbidden everywhere
    assert (
        api_client.get(
            "/api/v1/teachers/10/performance-score",
            headers={"Authorization": f"Bearer {guardian}"},
        ).status_code
        == 403
    )

    # Manual recalculation: teacher forbidden, cross-school admin forbidden, own admin selective teacher_ids allowed
    assert (
        api_client.post(
            "/api/v1/schools/1/teacher-performance/recalculate",
            json={"score_month": "2026-10-01"},
            headers={"Authorization": f"Bearer {teacher10}"},
        ).status_code
        == 403
    )
    assert (
        api_client.post(
            "/api/v1/schools/1/teacher-performance/recalculate",
            json={"score_month": "2026-10-01"},
            headers={"Authorization": f"Bearer {beta_admin}"},
        ).status_code
        == 403
    )
    resp_recalc = api_client.post(
        "/api/v1/schools/1/teacher-performance/recalculate",
        json={"score_month": "2026-10-01", "force_recalculate": True, "teacher_ids": [10]},
        headers={"Authorization": f"Bearer {alpha_admin}"},
    )
    assert resp_recalc.status_code == 200
    assert resp_recalc.json()["summary"]["processed_teachers"] == 1
    assert resp_recalc.json()["summary"]["successful_teachers"] == 1

    # Passing Swagger placeholder [0] or omitting teacher_ids automatically selects all school teachers (10, 11, 12)
    resp_recalc_all_zero = api_client.post(
        "/api/v1/schools/1/teacher-performance/recalculate",
        json={"score_month": "2026-10-01", "force_recalculate": True, "teacher_ids": [0]},
        headers={"Authorization": f"Bearer {alpha_admin}"},
    )
    assert resp_recalc_all_zero.status_code == 200
    assert resp_recalc_all_zero.json()["summary"]["total_teachers"] == 3
    assert resp_recalc_all_zero.json()["summary"]["processed_teachers"] == 3

    resp_recalc_omitted = api_client.post(
        "/api/v1/schools/1/teacher-performance/recalculate",
        json={"score_month": "2026-10-01", "force_recalculate": True},
        headers={"Authorization": f"Bearer {alpha_admin}"},
    )
    assert resp_recalc_omitted.status_code == 200
    assert resp_recalc_omitted.json()["summary"]["total_teachers"] == 3

    # Verify dashboard fields in detail response
    detail = api_client.get(
        "/api/v1/teachers/10/performance-score?score_month=2026-10-01",
        headers={"Authorization": f"Bearer {alpha_admin}"},
    ).json()["data"]
    assert "dashboard_summary" in detail
    assert "duties" in detail["dashboard_summary"]
    assert "academic_activity" in detail["dashboard_summary"]
    assert "deduction_reasons" in detail["dashboard_summary"]
    assert "unavailable_components" in detail["dashboard_summary"]


def test_academic_attendance_progress_and_scheduler_previous_month(db_session):
    """Tests 4, 5, 17: Academic exam fulfillment, attendance mgmt missing-days, progress dedup, scheduler job."""
    cfg = TeacherScoringConfig()
    ctx = TeacherAssignmentContext(
        teacher_id=10,
        school_id=1,
        name="T10",
        homeroom_class_id=5,
        timetable_class_subjects={(5, 1)},
        timetable_weekdays={1, 3},
        class_years={5: 10},
    )

    # Academic: 1 valid assessment (1/2 students = 50% completeness, 100% accuracy, 100% timely) + 2 expected exams (1 fulfilled = 50%)
    acad = calculate_teacher_academic_score(
        internal_rows=[
            {
                "internal_id": 1,
                "class_id": 5,
                "subject_id": 1,
                "exam_id": 1,
                "internal_name": "Mid Term",
                "max_marks": 50,
                "assessment_date": date(2026, 10, 10),
                "created_at": datetime(2026, 10, 11, 9, 0),
                "exam_date": date(2026, 10, 10),
            }
        ],
        mark_rows_by_internal={
            1: [
                {"mark_id": 1, "student_id": 1, "marks_obtained": 40, "status": "present"},
                # duplicate for student 1 -> deduplicated
                {"mark_id": 2, "student_id": 1, "marks_obtained": 45, "status": "present"},
            ]
        },
        class_student_counts={5: 2},
        expected_exam_obligations=[(1, 5, 1), (2, 5, 1)],
        config=cfg,
    )
    assert acad.available is True
    assert acad.completeness_score == pytest.approx(50.0)
    assert acad.accuracy_score == pytest.approx(100.0)
    assert acad.timeliness_score == pytest.approx(100.0)
    assert acad.exam_fulfillment_score == pytest.approx(50.0)
    assert acad.score == pytest.approx(70.0)  # 50*0.4 + 100*0.2 + 100*0.2 + 50*0.2 = 70

    # Attendance management: marked 1 of 4 active school days -> coverage = 25% (missing days not treated as completed!)
    att_res = calculate_teacher_attendance_mgmt_score(
        session_rows=[
            {
                "attendance_id": 1,
                "class_id": 5,
                "subject_id": 1,
                "period": 1,
                "session_date": date(2026, 10, 5),
                "created_at": datetime(2026, 10, 5, 9, 0),
            },
            # Duplicate submission for same class/date/period/subject -> deduplicated!
            {
                "attendance_id": 2,
                "class_id": 5,
                "subject_id": 1,
                "period": 1,
                "session_date": date(2026, 10, 5),
                "created_at": datetime(2026, 10, 5, 9, 5),
            },
        ],
        marked_by_att_id={
            2: [
                {"marked_id": 1, "student_id": 1, "status": "present"},
                {"marked_id": 2, "student_id": 2, "status": "absent"},
            ]
        },
        class_student_counts={5: 2},
        school_active_att_dates={
            date(2026, 10, 5),
            date(2026, 10, 6),
            date(2026, 10, 7),
            date(2026, 10, 8),
        },
        class_covered_dates_by_any_teacher={5: {date(2026, 10, 5)}},
        ctx=ctx,
        config=cfg,
    )
    assert att_res.available is True
    assert att_res.session_count == 1
    assert att_res.completeness_score == pytest.approx(100.0)
    assert att_res.timeliness_score == pytest.approx(100.0)
    assert att_res.coverage_score == pytest.approx(25.0)
    assert att_res.score == pytest.approx(85.0)  # 100*0.45 + 100*0.35 + 25*0.20 = 85

    # Student progress: deduplicated per (student_id, exam_id, indicator_id)
    prog_res = calculate_teacher_student_progress_score(
        competency_rows=[
            {
                "assessment_id": 1,
                "student_id": 1,
                "exam_id": 1,
                "indicator_id": 10,
                "rating": "A",
                "remarks": "Consistent effort",
                "assessment_date": date(2026, 10, 12),
                "student_class_id": 5,
            },
            {
                "assessment_id": 2,
                "student_id": 1,
                "exam_id": 1,
                "indicator_id": 10,
                "rating": "A",
                "remarks": "Consistent effort updated",
                "assessment_date": date(2026, 10, 13),
                "student_class_id": 5,
            },
        ],
        co_scholastic_rows=[],
        total_active_indicators=2,
        total_active_areas=0,
        class_student_counts={5: 2},
        ctx=ctx,
        config=cfg,
    )
    assert prog_res.available is True
    assert prog_res.competency_record_count == 1
    assert prog_res.student_coverage_score == pytest.approx(50.0)
    assert prog_res.indicator_completeness_score == pytest.approx(50.0)
    assert prog_res.documentation_quality_score == pytest.approx(100.0)
    assert prog_res.score == pytest.approx(62.5)  # 50*0.40 + 50*0.35 + 100*0.25 = 62.5

    # Scheduler job runner on seeded SQLite dataset
    _seed_multi_school_teacher_dataset(db_session)
    from app.services.teacher_performance_scoring.scheduler import (
        run_monthly_teacher_scoring_job,
    )

    def _session_factory():
        return sessionmaker(
            autocommit=False, autoflush=False, bind=db_session.get_bind()
        )()

    job_res = run_monthly_teacher_scoring_job(
        session_factory=_session_factory,
        score_month=date(2026, 10, 1),
        force_recalculate=True,
        config=cfg,
    )
    assert job_res["status"] == "completed"
    assert job_res["succeeded_schools"] == 2
    assert job_res["failed_schools_count"] == 0


def test_lack_of_data_no_snapshot_and_missing_table(db_session):
    """Gracefully returns insufficient_data / empty payloads when no snapshot exists or table is missing."""
    _seed_multi_school_teacher_dataset(db_session)

    # 1. Existing teacher with NO snapshot calculated yet -> insufficient_data (not 404/500)
    detail = get_teacher_performance_score(db_session, teacher_id=10)
    assert detail["calculation_status"] == "insufficient_data"
    assert detail["overall_score"] is None
    assert detail["rank_in_school"] is None
    assert detail["monthly_history"] == []
    assert detail["message"] is not None

    hist = get_teacher_performance_history(db_session, teacher_id=10)
    assert hist["history"] == []
    assert hist["trend_summary"]["total_snapshots"] == 0

    school_list = get_school_teacher_scores(db_session, school_id=1)
    assert school_list["total_records"] == 0
    assert school_list["items"] == []

    # 2. Missing teacher_performance_scores table -> graceful insufficient_data / empty (not 500)
    db_session.execute(text("DROP TABLE teacher_performance_scores"))
    db_session.commit()

    detail_missing = get_teacher_performance_score(db_session, teacher_id=10)
    assert detail_missing["calculation_status"] == "insufficient_data"
    assert detail_missing["overall_score"] is None

    hist_missing = get_teacher_performance_history(db_session, teacher_id=10)
    assert hist_missing["history"] == []

    school_missing = get_school_teacher_scores(db_session, school_id=1)
    assert school_missing["total_records"] == 0
    assert school_missing["items"] == []
