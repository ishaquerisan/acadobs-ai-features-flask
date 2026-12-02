"""Unit & integration tests for stateless Student Subject-Wise Next Exam Mark Prediction.

Tests all core rules and the 3 real-time GET endpoints:
- GET /api/v1/students/{student_id}/next-exam-predictions
- GET /api/v1/students/{student_id}/subjects/{subject_id}/next-exam-prediction
- GET /api/v1/classes/{class_id}/next-exam-predictions?subject_id={subject_id}
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import date
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config.next_exam_prediction_config import NextExamPredictionConfig
from app.database.connection import get_db
from app.routers import next_exam_prediction as prediction_router_module
from app.services.next_exam_prediction.homework_performance_service import (
    calculate_homework_performance,
)
from app.services.next_exam_prediction.main_exam_service import identify_latest_main_exam
from app.services.next_exam_prediction.prediction_calculator import (
    calculate_subject_next_exam_prediction,
)
from app.services.next_exam_prediction.prediction_service import (
    get_class_next_exam_predictions,
    get_student_all_subject_predictions,
    get_student_subject_prediction_detail,
)
from app.services.next_exam_prediction.regular_internal_service import (
    calculate_regular_internal_performance,
)

TEST_JWT_SECRET = "test-acadobs-prediction-secret-key"


def _make_hs256_jwt(payload: Dict[str, Any], secret: str = TEST_JWT_SECRET) -> str:
    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header_b64 = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    payload_b64 = _b64(json.dumps(payload).encode("utf-8"))
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{header_b64}.{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{header_b64}.{payload_b64}.{_b64(sig)}"


def _create_sqlite_test_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    with engine.begin() as conn:
        for ddl in (
            """CREATE TABLE schools (
                id INTEGER PRIMARY KEY, name VARCHAR(255), education_year_start DATE,
                status VARCHAR(30) DEFAULT 'active', trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE users (
                id INTEGER PRIMARY KEY, school_id INTEGER, role VARCHAR(30),
                name VARCHAR(255), status VARCHAR(30) DEFAULT 'active', trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id INTEGER)""",
            """CREATE TABLE staffs (
                id INTEGER PRIMARY KEY, user_id INTEGER, school_id INTEGER,
                class_id INTEGER, trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE timetables (
                id INTEGER PRIMARY KEY, school_id INTEGER, class_id INTEGER, staff_id INTEGER
            )""",
            """CREATE TABLE staff_permissions (
                id INTEGER PRIMARY KEY, user_id INTEGER, students INTEGER DEFAULT 0,
                reports INTEGER DEFAULT 0, aiAnalytics INTEGER DEFAULT 0
            )""",
            """CREATE TABLE classes (
                id INTEGER PRIMARY KEY, school_id INTEGER, classname VARCHAR(255),
                year INTEGER, division VARCHAR(20), trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE subjects (
                id INTEGER PRIMARY KEY, school_id INTEGER, subject_name VARCHAR(255), trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE students (
                id INTEGER PRIMARY KEY, school_id INTEGER, guardian_id INTEGER, class_id INTEGER,
                reg_no VARCHAR(255), roll_number INTEGER, full_name VARCHAR(255),
                status VARCHAR(30) DEFAULT 'active', trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE exams (
                id INTEGER PRIMARY KEY, school_id INTEGER, exam_name VARCHAR(255),
                education_year VARCHAR(255), trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE internal_marks (
                id INTEGER PRIMARY KEY, school_id INTEGER, class_id INTEGER, subject_id INTEGER,
                internal_name VARCHAR(255), max_marks DECIMAL(5,2), date DATE,
                exam_id INTEGER, trash INTEGER DEFAULT 0
            )""",
            """CREATE TABLE marks (
                id INTEGER PRIMARY KEY, internal_id INTEGER, student_id INTEGER,
                marks_obtained DECIMAL(5,2), status VARCHAR(20)
            )""",
            """CREATE TABLE homeworks (
                id INTEGER PRIMARY KEY, school_id INTEGER, teacher_id INTEGER, class_id INTEGER,
                subject_id INTEGER, title VARCHAR(255), due_date DATE, type VARCHAR(20),
                trash INTEGER DEFAULT 0, createdAt DATETIME
            )""",
            """CREATE TABLE homework_assignments (
                id INTEGER PRIMARY KEY, homework_id INTEGER, student_id INTEGER, remarks VARCHAR(255),
                points INTEGER DEFAULT 0, solved_file VARCHAR(255), is_seen INTEGER DEFAULT 0,
                createdAt DATETIME
            )""",
        ):
            conn.execute(text(ddl))

    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, TestingSession


@pytest.fixture
def db_session():
    _engine, SessionFactory = _create_sqlite_test_db()
    db = SessionFactory()
    try:
        yield db
    finally:
        db.close()


def _exec_script(db: Session, sql: str) -> None:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    for stmt in "\n".join(lines).split(";"):
        cleaned = stmt.strip()
        if cleaned:
            db.execute(text(cleaned))


def _seed_integration_db(db: Session) -> None:
    _exec_script(
        db,
        """
        INSERT INTO schools (id, name, education_year_start, status, trash) VALUES
            (1, 'Alpha High', '2026-06-01', 'active', 0),
            (2, 'Beta Academy', '2026-06-01', 'active', 0);

        INSERT INTO users (id, school_id, role, name, status, trash) VALUES
            (1, NULL, 'superadmin', 'Super Admin', 'active', 0),
            (2, 1, 'admin', 'Alpha Admin', 'active', 0),
            (3, 2, 'admin', 'Beta Admin', 'active', 0),
            (4, 1, 'teacher', 'Class 10 Teacher', 'active', 0),
            (5, 1, 'teacher', 'Other Class Teacher', 'active', 0),
            (6, 1, 'guardian', 'Parent One', 'active', 0),
            (7, 1, 'guardian', 'Parent Two', 'active', 0);

        INSERT INTO classes (id, school_id, classname, year, division, trash) VALUES
            (10, 1, '10 A', 10, 'A', 0),
            (11, 1, '10 B', 10, 'B', 0),
            (20, 2, '10 A', 10, 'A', 0);

        INSERT INTO staffs (id, user_id, school_id, class_id, trash) VALUES
            (1, 4, 1, 10, 0),
            (2, 5, 1, 11, 0);

        INSERT INTO subjects (id, school_id, subject_name, trash) VALUES
            (101, 1, 'Mathematics', 0),
            (102, 1, 'Science', 0),
            (201, 2, 'Mathematics', 0);

        INSERT INTO students (id, school_id, guardian_id, class_id, reg_no, roll_number, full_name, status, trash) VALUES
            (1001, 1, 6, 10, 'REG001', 1, 'Aarav Nair', 'active', 0),
            (1002, 1, 7, 10, 'REG002', 2, 'Diya Menon', 'active', 0),
            (2001, 2, 7, 20, 'REG901', 1, 'Other School Student', 'active', 0);

        INSERT INTO exams (id, school_id, exam_name, education_year, trash) VALUES
            (501, 1, 'Term 1 Exam', '2026-2027', 0),
            (502, 1, 'Term 2 Exam', '2026-2027', 0),
            (503, 1, 'Deleted Exam', '2026-2027', 1);

        INSERT INTO internal_marks (id, school_id, class_id, subject_id, internal_name, max_marks, date, exam_id, trash) VALUES
            (1, 1, 10, 101, 'Term 1', 100, '2026-10-01', 501, 0),
            (2, 1, 10, 101, 'Unit Test 1', 20, '2026-10-12', NULL, 0),
            (3, 1, 10, 101, 'Unit Test 2', 20, '2026-10-22', NULL, 0),
            (4, 1, 10, 101, 'Deleted Internal', 20, '2026-10-25', NULL, 1),
            (5, 1, 10, 101, 'Future Internal', 20, '2026-12-20', NULL, 0),
            (6, 1, 10, 102, 'Term 1', 100, '2026-10-01', 501, 0),
            (7, 1, 10, 102, 'Science Quiz 1', 20, '2026-10-15', NULL, 0);

        INSERT INTO marks (id, internal_id, student_id, marks_obtained, status) VALUES
            (1, 1, 1001, 60, 'present'),
            (2, 2, 1001, 15, 'present'),
            (3, 3, 1001, 17, 'present'),
            (4, 4, 1001, 0, 'present'),
            (5, 5, 1001, 2, 'present'),
            (6, 6, 1001, 80, 'present'),
            (7, 7, 1001, 10, 'present'),
            (8, 1, 1002, 95, 'present'),
            (9, 2, 1002, 20, 'present');

        INSERT INTO homeworks (id, school_id, teacher_id, class_id, subject_id, title, due_date, type, trash, createdAt) VALUES
            (1, 1, 4, 10, 101, 'Pre-Exam HW', '2026-09-25', 'online', 0, '2026-09-20 10:00:00'),
            (2, 1, 4, 10, 101, 'Algebra HW 1', '2026-10-10', 'online', 0, '2026-10-08 10:00:00'),
            (3, 1, 4, 10, 101, 'Algebra HW 2', '2026-10-20', 'online', 0, '2026-10-18 10:00:00'),
            (4, 1, 4, 10, 101, 'Deleted HW', '2026-10-22', 'online', 1, '2026-10-20 10:00:00'),
            (5, 1, 4, 10, 102, 'Science HW 1', '2026-10-14', 'offline', 0, '2026-10-12 10:00:00');

        INSERT INTO homework_assignments (id, homework_id, student_id, points, solved_file, is_seen, createdAt) VALUES
            (1, 1, 1001, 1, NULL, 1, '2026-09-20 10:00:00'),
            (2, 2, 1001, 4, 'hw1.pdf', 1, '2026-10-08 10:00:00'),
            (3, 3, 1001, 5, 'hw2.pdf', 1, '2026-10-18 10:00:00'),
            (4, 4, 1001, 1, NULL, 1, '2026-10-20 10:00:00'),
            (5, 5, 1001, 2, NULL, 1, '2026-10-12 10:00:00');
        """,
    )
    db.commit()


def test_main_exam_selection_and_classification():
    cfg = NextExamPredictionConfig()
    rows = [
        {"mark_id": 1, "internal_id": 10, "subject_id": 1, "exam_id": None, "internal_name": "Term Practice", "max_marks": 20, "marks_obtained": 18, "mark_status": "present", "assessment_date": date(2026, 9, 15)},
        {"mark_id": 2, "internal_id": 11, "subject_id": 1, "exam_id": 2, "internal_name": "PT", "max_marks": 20, "marks_obtained": 19, "mark_status": "present", "assessment_date": date(2026, 10, 20)},
        {"mark_id": 3, "internal_id": 12, "subject_id": 1, "exam_id": 1, "internal_name": "Term 1", "max_marks": 100, "marks_obtained": 55, "mark_status": "present", "assessment_date": date(2026, 8, 1)},
        {"mark_id": 4, "internal_id": 13, "subject_id": 1, "exam_id": 3, "internal_name": "Mid Term", "max_marks": 80, "marks_obtained": 60, "mark_status": "present", "assessment_date": date(2026, 10, 1)},
    ]
    result = identify_latest_main_exam(rows, cfg, as_of_date=date(2026, 11, 1))
    assert result.latest_main_exam is not None
    assert result.latest_main_exam.exam_id == 3
    assert result.latest_main_exam.normalized_percentage == pytest.approx(75.0)
    assert result.non_main_exam_linked_count == 1


def test_regular_internal_improvement_decline_and_recency():
    cfg_unweighted = NextExamPredictionConfig(internal_recency_step=0.0)
    cfg_recency = NextExamPredictionConfig(internal_recency_step=0.25)
    baseline_date = date(2026, 10, 1)

    rows = [
        {"mark_id": 1, "internal_id": 100, "exam_id": None, "internal_name": "Pre-exam", "max_marks": 20, "marks_obtained": 2, "mark_status": "present", "assessment_date": date(2026, 9, 20)},
        {"mark_id": 2, "internal_id": 102, "exam_id": 9, "internal_name": "PT", "max_marks": 20, "marks_obtained": 4, "mark_status": "present", "assessment_date": date(2026, 10, 5)},
        {"mark_id": 3, "internal_id": 103, "exam_id": None, "internal_name": "Internal 1", "max_marks": 20, "marks_obtained": 12, "mark_status": "present", "assessment_date": date(2026, 10, 10)},
        {"mark_id": 4, "internal_id": 104, "exam_id": None, "internal_name": "Internal 2", "max_marks": 20, "marks_obtained": 15, "mark_status": "present", "assessment_date": date(2026, 10, 18)},
        {"mark_id": 5, "internal_id": 105, "exam_id": None, "internal_name": "Internal 3", "max_marks": 20, "marks_obtained": 17, "mark_status": "present", "assessment_date": date(2026, 10, 25)},
    ]

    unw = calculate_regular_internal_performance(rows, baseline_date, cfg_unweighted)
    assert unw.count == 3
    assert unw.simple_average == pytest.approx(73.3333, abs=1e-2)
    assert unw.improvement_delta == pytest.approx(25.0)
    assert unw.trend == "improving"

    rec = calculate_regular_internal_performance(rows, baseline_date, cfg_recency)
    assert rec.recency_weighted_average is not None and rec.simple_average is not None
    assert rec.recency_weighted_average > rec.simple_average


def test_homework_trends_is_seen_and_unmarked_fairness():
    cfg = NextExamPredictionConfig(homework_max_points=5.0)
    baseline_date = date(2026, 10, 1)

    imp_rows = [
        {"assignment_id": 1, "homework_id": 1, "points": 2, "due_date": date(2026, 10, 5)},
        {"assignment_id": 2, "homework_id": 2, "points": 5, "due_date": date(2026, 10, 15)},
    ]
    res_imp = calculate_homework_performance(imp_rows, baseline_date, cfg, as_of_date=date(2026, 10, 25))
    assert res_imp.available is True
    assert res_imp.homework_score == pytest.approx(70.0)
    assert res_imp.trend == "improving"

    unmarked = [
        {"assignment_id": 20, "homework_id": 20, "points": 0, "solved_file": None, "is_seen": 1, "due_date": date(2026, 10, 12)},
    ]
    res_unm = calculate_homework_performance(unmarked, baseline_date, cfg, as_of_date=date(2026, 10, 25))
    assert res_unm.available is False
    assert res_unm.homework_score is None
    assert res_unm.submitted_count == 0


def test_formula_weight_normalization_and_scaling():
    cfg = NextExamPredictionConfig(internal_recency_step=0.0, homework_max_points=5.0)
    rows = [
        {"mark_id": 1, "internal_id": 1, "subject_id": 1, "subject_name": "Mathematics", "exam_id": 1, "internal_name": "Term 1", "max_marks": 100, "marks_obtained": 60, "mark_status": "present", "assessment_date": date(2026, 10, 1)},
        {"mark_id": 2, "internal_id": 2, "subject_id": 1, "exam_id": None, "internal_name": "Internal 1", "max_marks": 20, "marks_obtained": 16, "mark_status": "present", "assessment_date": date(2026, 10, 15)},
    ]
    hw_rows = [{"assignment_id": 1, "homework_id": 1, "points": 4.5, "due_date": date(2026, 10, 12)}]

    main_sel = identify_latest_main_exam(rows, cfg)
    int_perf = calculate_regular_internal_performance(rows, date(2026, 10, 1), cfg)
    hw_perf = calculate_homework_performance(hw_rows, date(2026, 10, 1), cfg)

    pred = calculate_subject_next_exam_prediction(1, "Mathematics", main_sel, int_perf, hw_perf, cfg, target_max_marks=80.0)
    assert pred.predicted_percentage == pytest.approx(74.5)
    assert pred.predicted_marks == pytest.approx(59.6)

    empty_hw = calculate_homework_performance([], date(2026, 10, 1), cfg)
    pred_no_hw = calculate_subject_next_exam_prediction(1, "Mathematics", main_sel, int_perf, empty_hw, cfg)
    assert pred_no_hw.predicted_percentage == pytest.approx(71.76, abs=0.02)

    empty_int = calculate_regular_internal_performance([], date(2026, 10, 1), cfg)
    pred_no_int = calculate_subject_next_exam_prediction(1, "Mathematics", main_sel, empty_int, hw_perf, cfg)
    assert pred_no_int.confidence_level == "low"
    assert pred_no_int.effective_weights["main_exam"] == pytest.approx(0.70, abs=1e-4)


def test_stateless_live_calculation_isolation_and_updates(db_session: Session):
    _seed_integration_db(db_session)
    cfg = NextExamPredictionConfig(internal_recency_step=0.0, homework_max_points=5.0)

    res = get_student_all_subject_predictions(
        db=db_session, student_id=1001, school_id=1, as_of_date=date(2026, 10, 30), config=cfg
    )
    assert res["total_subjects"] == 2
    by_subj = {p["subject_id"]: p for p in res["predictions"]}
    assert by_subj[101]["predicted_percentage"] == pytest.approx(74.5)
    assert by_subj[102]["predicted_percentage"] == pytest.approx(59.0)

    # Adding a new mark is immediately reflected on the next GET (no DB storage needed)
    _exec_script(
        db_session,
        """
        INSERT INTO internal_marks (id, school_id, class_id, subject_id, internal_name, max_marks, date, exam_id, trash)
        VALUES (8, 1, 10, 101, 'Unit Test 3', 20, '2026-10-28', NULL, 0);
        INSERT INTO marks (id, internal_id, student_id, marks_obtained, status)
        VALUES (10, 8, 1001, 20, 'present');
        """,
    )
    db_session.commit()

    detail = get_student_subject_prediction_detail(
        db=db_session, student_id=1001, subject_id=101, school_id=1, as_of_date=date(2026, 10, 30), config=cfg
    )
    assert detail["prediction"]["predicted_percentage"] > 74.5

    # Class-wise bulk calculation for subject 101 returns both students in class 10
    cls_res = get_class_next_exam_predictions(
        db=db_session, class_id=10, school_id=1, subject_id=101, as_of_date=date(2026, 10, 30), config=cfg
    )
    assert cls_res["pagination"]["total_records"] == 2
    assert cls_res["subject"]["subject_name"] == "Mathematics"


def test_api_endpoints_required_subject_id_auth_and_isolation(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("JWT_SECRET", TEST_JWT_SECRET)

    _engine, SessionFactory = _create_sqlite_test_db()
    seed_db = SessionFactory()
    _seed_integration_db(seed_db)
    seed_db.close()

    test_app = FastAPI()
    test_app.include_router(prediction_router_module.router)

    def _override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    test_app.dependency_overrides[get_db] = _override_get_db
    client = TestClient(test_app)

    def _auth(user_id: int, role: str, school_id: int | None):
        token = _make_hs256_jwt(
            {"user_id": user_id, "role": role, "school_id": school_id, "exp": int(time.time()) + 3600}
        )
        return {"Authorization": f"Bearer {token}"}

    # Missing token -> 401
    assert client.get("/api/v1/students/1001/next-exam-predictions").status_code == 401

    # Class endpoint requires subject_id -> 422 when omitted
    assert (
        client.get("/api/v1/classes/10/next-exam-predictions", headers=_auth(2, "admin", 1)).status_code
        == 422
    )

    # All 3 GET endpoints succeed for own-school admin
    assert (
        client.get(
            "/api/v1/classes/10/next-exam-predictions?subject_id=101&as_of_date=2026-10-30",
            headers=_auth(2, "admin", 1),
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/students/1001/next-exam-predictions?as_of_date=2026-10-30",
            headers=_auth(2, "admin", 1),
        ).status_code
        == 200
    )
    r_subj = client.get(
        "/api/v1/students/1001/subjects/101/next-exam-prediction?target_max_marks=80&as_of_date=2026-10-30",
        headers=_auth(2, "admin", 1),
    )
    assert r_subj.status_code == 200
    assert r_subj.json()["prediction"]["predicted_max_marks"] == pytest.approx(80.0)

    # Cross-school admin -> 403
    assert (
        client.get(
            "/api/v1/classes/10/next-exam-predictions?subject_id=101", headers=_auth(3, "admin", 2)
        ).status_code
        == 403
    )

    # Assigned teacher -> 200; unassigned teacher -> 403
    assert (
        client.get(
            "/api/v1/classes/10/next-exam-predictions?subject_id=101", headers=_auth(4, "teacher", 1)
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/classes/10/next-exam-predictions?subject_id=101", headers=_auth(5, "teacher", 1)
        ).status_code
        == 403
    )

    # Guardian: own child -> 200; other child -> 403; class endpoint -> 403
    assert (
        client.get("/api/v1/students/1001/next-exam-predictions", headers=_auth(6, "guardian", 1)).status_code
        == 200
    )
    assert (
        client.get("/api/v1/students/1002/next-exam-predictions", headers=_auth(6, "guardian", 1)).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/classes/10/next-exam-predictions?subject_id=101", headers=_auth(6, "guardian", 1)
        ).status_code
        == 403
    )

    # Dashboard HTML -> 200
    r_dash = client.get("/dashboard/next-exam-predictions")
    assert r_dash.status_code == 200
    assert "Estimated Next Exam Marks" in r_dash.text
