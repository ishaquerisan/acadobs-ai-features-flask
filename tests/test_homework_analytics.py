"""Comprehensive Unit & Integration Tests for Homework Intelligence Analytics.

Tests:
1. Pure unit tests for each of the 5 independent analytical functions:
   - calculate_homework_performance_trend (historical & weekly, insufficient data, unmarked exclusion)
   - detect_repeated_low_scores (consecutive streaks unbroken by unmarked rows, subject & multi-subject rules)
   - calculate_homework_consistency (marking coverage distinction, weekly buckets, longest gap)
   - detect_sudden_learning_change (7d vs previous 7d vs 60d baseline, exact supportive wording)
   - analyze_homework_workload (3-signal overload gate, strict due_date handling, exact wording)
2. Data hygiene: duplicates, null dates, invalid scores (>5 / <0), missing subjects, Asia/Kolkata week clamping.
3. End-to-end FastAPI integration tests with JWT auth & RBAC using sample student_id=516:
   - GET /api/analytics/homework/student/516/historical
   - GET /api/analytics/homework/student/516/weekly (current week & custom previous week)
   - GET /api/analytics/homework/student/516/teacher (class average comparison + 5-question evidence insights)
   - Strict parent ownership, teacher class scoping, guardian block on /teacher, and cross-school isolation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import date, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config.homework_analytics_config import HomeworkAnalyticsConfig
from app.database.connection import get_db
from app.routers.homework_analytics import router as homework_analytics_router
from app.services.homework_analytics.analytics import (
    analyze_homework_workload,
    calculate_homework_consistency,
    calculate_homework_performance_trend,
    detect_repeated_low_scores,
    detect_sudden_learning_change,
    normalize_homework_records,
    resolve_historical_period,
    resolve_weekly_period,
)
from app.services.homework_analytics.reports import (
    generate_historical_homework_report,
    generate_teacher_homework_view,
    generate_weekly_homework_report,
)

TEST_JWT_SECRET = "unit-test-acadobs-homework-analytics-secret"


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


def _rec(
    hw_id: int,
    due: date | None,
    points: int | None,
    subject_name: str | None = "Mathematics",
    title: str | None = None,
    assignment_id: int | None = None,
    created_at: datetime | None = None,
    student_id: int = 516,
    school_id: int = 1,
) -> dict:
    return {
        "assignment_id": assignment_id or hw_id * 10,
        "homework_id": hw_id,
        "student_id": student_id,
        "school_id": school_id,
        "subject_id": 1 if subject_name == "Mathematics" else 2,
        "subject_name": subject_name,
        "title": title or f"HW {hw_id}",
        "due_date": due,
        "homework_created_at": created_at or (datetime.combine(due, datetime.min.time()) if due else None),
        "homework_type": "offline",
        "points": points,
        "remarks": None,
    }


# ---------------------------------------------------------------------------
# 1. Date Resolution & Data Hygiene Unit Tests
# ---------------------------------------------------------------------------


def test_resolve_weekly_period_clamps_current_week_to_today():
    # Wednesday 2026-11-18 -> Monday is 2026-11-16, clamped end_date is 2026-11-18 (not Sunday 2026-11-22)
    today = date(2026, 11, 18)
    start, end = resolve_weekly_period(week_start=None, reference_today=today)
    assert start == date(2026, 11, 16)
    assert end == date(2026, 11, 18)

    # Past week returns full Monday..Sunday
    past_start, past_end = resolve_weekly_period(
        week_start=date(2026, 11, 4), reference_today=today
    )
    assert past_start == date(2026, 11, 2)
    assert past_end == date(2026, 11, 8)


def test_resolve_historical_period_60_days():
    today = date(2026, 11, 30)
    start, end = resolve_historical_period(reference_today=today)
    assert end == today
    assert (end - start).days + 1 == 60


def test_normalize_handles_duplicates_unmarked_invalid_and_missing_subject():
    d = date(2026, 11, 10)
    rows = [
        _rec(1, d, 2, subject_name="Math", assignment_id=100),
        _rec(1, d, 4, subject_name="Math", assignment_id=105),  # Duplicate -> keeps higher assignment_id
        _rec(2, d, 0, subject_name=None),  # points=0 -> unmarked, missing subject -> Unspecified Subject
        _rec(3, d, 9, subject_name="Science"),  # invalid score > 5
        _rec(4, None, 5, subject_name="English", created_at=datetime(2026, 11, 9, 10, 0)),  # null due_date fallback
    ]
    norm = normalize_homework_records(rows)
    assert len(norm) == 4
    by_id = {r.homework_id: r for r in norm}

    assert by_id[1].score == 4.0 and by_id[1].is_marked
    assert by_id[2].score is None and by_id[2].is_unmarked and by_id[2].subject_name == "Unspecified Subject"
    assert by_id[3].score is None and by_id[3].is_invalid_score and not by_id[3].is_marked
    assert by_id[4].due_date is None and by_id[4].effective_date == date(2026, 11, 9) and by_id[4].score == 5.0


# ---------------------------------------------------------------------------
# 2. Function 1 – Homework Performance Trend
# ---------------------------------------------------------------------------


def test_function_1_performance_trend_declining_and_excludes_unmarked():
    end = date(2026, 11, 30)
    start = end - timedelta(days=59)
    rows = [
        # Previous 1 month (Oct 25 - Nov 23): high scores (4, 5, 4 -> avg 4.33 = 86.67%)
        _rec(1, date(2026, 11, 5), 4),
        _rec(2, date(2026, 11, 12), 5),
        _rec(3, date(2026, 11, 20), 4),
        # Recent 1 week (Nov 24 - Nov 30): lower scores (2, 2, 3 -> avg 2.33 = 46.67%) + unmarked 0
        _rec(4, date(2026, 11, 24), 2),
        _rec(5, date(2026, 11, 25), 0),  # Unmarked must NOT be treated as 0 score
        _rec(6, date(2026, 11, 27), 2),
        _rec(7, date(2026, 11, 29), 3),
    ]
    res = calculate_homework_performance_trend(516, start, end, 1, records=rows, mode="historical")
    assert res["status"] == "declining"
    assert res["performance_direction"] == "downward"
    assert res["comparison_windows"]["recent"]["start_date"] == "2026-11-24"
    assert res["comparison_windows"]["recent"]["end_date"] == "2026-11-30"
    assert res["comparison_windows"]["previous"]["start_date"] == "2026-10-25"
    assert res["comparison_windows"]["previous"]["end_date"] == "2026-11-23"
    assert res["total_homework_assignments"] == 7
    assert res["marked_homework_count"] == 6
    assert res["unmarked_homework_count"] == 1
    assert res["previous_period_average"] == 4.33
    assert res["recent_period_average"] == 2.33
    assert res["score_change_percentage"] <= -15.0


def test_function_1_performance_trend_insufficient_data():
    end = date(2026, 11, 30)
    start = end - timedelta(days=59)
    rows = [
        _rec(1, date(2026, 11, 25), 4),
        _rec(2, date(2026, 11, 26), 0),
    ]
    res = calculate_homework_performance_trend(516, start, end, 1, records=rows, mode="historical")
    assert res["status"] == "insufficient_data"


# ---------------------------------------------------------------------------
# 3. Function 2 – Repeated Low Score Alert
# ---------------------------------------------------------------------------


def test_function_2_repeated_low_scores_unmarked_does_not_break_streak():
    start = date(2026, 11, 1)
    end = date(2026, 11, 30)
    rows = [
        _rec(1, date(2026, 11, 2), 4, "Mathematics", "Algebra 1"),
        _rec(2, date(2026, 11, 5), 2, "Science", "Forces Lab"),
        _rec(3, date(2026, 11, 7), 0, "Science", "Unmarked Sheet"),  # Must NOT break streak
        _rec(4, date(2026, 11, 10), 1, "Science", "Motion Problems"),
        _rec(5, date(2026, 11, 14), 2, "Science", "Energy Quiz"),
    ]
    res = detect_repeated_low_scores(516, start, end, 1, records=rows)
    assert res["status"] == "repeated_difficulty_alert"
    assert res["total_marked_homework"] == 4
    assert res["low_score_count"] == 3
    assert res["consecutive_low_score_count"] == 3
    assert "consecutive_low_scores" in res["triggered_rules"]
    assert "repeated_subject_low_scores" in res["triggered_rules"]
    assert len(res["triggering_records"]) == 3
    assert "lazy" not in res["parent_recommendation"].lower()
    assert "weak" not in res["parent_recommendation"].lower()


# ---------------------------------------------------------------------------
# 4. Function 3 – Homework Consistency
# ---------------------------------------------------------------------------


def test_function_3_consistency_flags_low_marking_coverage():
    start = date(2026, 11, 1)
    end = date(2026, 11, 30)
    rows = [
        _rec(1, date(2026, 11, 2), 4),
        _rec(2, date(2026, 11, 5), 0),
        _rec(3, date(2026, 11, 10), 0),
        _rec(4, date(2026, 11, 15), 0),
        _rec(5, date(2026, 11, 20), 0),
    ]
    res = calculate_homework_consistency(516, start, end, 1, records=rows)
    assert res["consistency_status"] == "limited_by_marking_coverage"
    assert res["marking_coverage_percentage"] == 20.0
    assert res["unmarked_assignments"] == 4
    assert res["data_quality_distinction"]["data_limitation_note"] is not None


# ---------------------------------------------------------------------------
# 5. Function 4 – Sudden Learning Change
# ---------------------------------------------------------------------------


def test_function_4_sudden_learning_change_significant_decline():
    end = date(2026, 11, 30)
    start = end - timedelta(days=59)
    rows = [
        # Baseline earlier in 60d
        _rec(1, date(2026, 10, 15), 4),
        _rec(2, date(2026, 10, 22), 5),
        # Previous 7 days (Nov 17 - Nov 23): avg 4.5 (90%)
        _rec(3, date(2026, 11, 18), 4),
        _rec(4, date(2026, 11, 21), 5),
        # Latest 7 days (Nov 24 - Nov 30): avg 2.5 (50%) -> -40 percentage points
        _rec(5, date(2026, 11, 25), 2),
        _rec(6, date(2026, 11, 28), 3),
    ]
    res = detect_sudden_learning_change(516, start, end, 1, records=rows)
    assert res["status"] == "significant_decline"
    assert res["change_direction"] == "decline"
    assert res["score_change_percentage"] == -40.0
    assert "supportive conversation" in res["parent_recommendation"].lower()


# ---------------------------------------------------------------------------
# 6. Function 5 – Homework Workload & Overload Signal
# ---------------------------------------------------------------------------


def test_function_5_workload_requires_all_three_signals():
    end = date(2026, 11, 30)
    start = date(2026, 11, 24)
    # 60-day baseline: light normal workload (~1 assignment/week) with strong scores (4-5/5)
    baseline = [
        _rec(1, date(2026, 10, 5), 5),
        _rec(2, date(2026, 10, 12), 4),
        _rec(3, date(2026, 10, 19), 5),
        _rec(4, date(2026, 10, 26), 4),
        _rec(5, date(2026, 11, 2), 5),
        _rec(6, date(2026, 11, 9), 4),
        _rec(7, date(2026, 11, 16), 5),
        # Target week (Nov 24-30): 5 assignments clustered in 3 days AND scores drop to 2/5
        _rec(8, date(2026, 11, 25), 2, "Mathematics"),
        _rec(9, date(2026, 11, 25), 2, "Science"),
        _rec(10, date(2026, 11, 26), 2, "English"),
        _rec(11, date(2026, 11, 26), 2, "History"),
        _rec(12, date(2026, 11, 27), 3, "Geography"),
    ]
    res = analyze_homework_workload(
        516, start, end, 1, records=baseline, baseline_records=baseline
    )
    assert res["workload_status"] == "possible_workload_concern"
    assert res["overload_signals"]["higher_than_historical_average"] is True
    assert res["overload_signals"]["clustered_due_dates"] is True
    assert res["overload_signals"]["performance_decreased_during_period"] is True
    assert "coordinate due dates" in res["recommendation"].lower()


def test_function_5_workload_high_volume_without_score_drop_is_not_overload():
    end = date(2026, 11, 30)
    start = date(2026, 11, 24)
    baseline = [
        _rec(1, date(2026, 10, 5), 4),
        _rec(2, date(2026, 10, 19), 4),
        _rec(3, date(2026, 11, 2), 4),
        # Target week: 5 assignments clustered, but scores stay high (4-5/5)
        _rec(8, date(2026, 11, 25), 5),
        _rec(9, date(2026, 11, 25), 4),
        _rec(10, date(2026, 11, 26), 5),
        _rec(11, date(2026, 11, 26), 4),
        _rec(12, date(2026, 11, 27), 5),
    ]
    res = analyze_homework_workload(
        516, start, end, 1, records=baseline, baseline_records=baseline
    )
    assert res["workload_status"] == "elevated_workload_stable_performance"
    assert res["overload_signals"]["performance_decreased_during_period"] is False


# ---------------------------------------------------------------------------
# 7. Integration Tests (SQLite + FastAPI TestClient + JWT RBAC, student_id=516)
# ---------------------------------------------------------------------------


def _setup_test_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    ddl = [
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            school_id INTEGER NOT NULL,
            role VARCHAR(30) NOT NULL,
            status VARCHAR(20) DEFAULT 'active',
            trash INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE classes (
            id INTEGER PRIMARY KEY,
            classname VARCHAR(255) NOT NULL,
            division VARCHAR(20),
            school_id INTEGER NOT NULL,
            trash INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE staffs (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            school_id INTEGER NOT NULL,
            class_id INTEGER NULL,
            trash INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE timetables (
            id INTEGER PRIMARY KEY,
            staff_id INTEGER NOT NULL,
            school_id INTEGER NOT NULL,
            class_id INTEGER NULL
        )
        """,
        """
        CREATE TABLE staff_permissions (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            students INTEGER DEFAULT 0,
            reports INTEGER DEFAULT 0,
            aiAnalytics INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE students (
            id INTEGER PRIMARY KEY,
            school_id INTEGER NOT NULL,
            guardian_id INTEGER NOT NULL,
            class_id INTEGER NULL,
            reg_no VARCHAR(50),
            roll_number INTEGER,
            full_name VARCHAR(255) NOT NULL,
            status VARCHAR(20) DEFAULT 'active',
            trash INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE subjects (
            id INTEGER PRIMARY KEY,
            subject_name VARCHAR(255) NOT NULL,
            school_id INTEGER,
            trash INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE homeworks (
            id INTEGER PRIMARY KEY,
            school_id INTEGER NOT NULL,
            teacher_id INTEGER NOT NULL,
            class_id INTEGER NOT NULL,
            subject_id INTEGER NULL,
            title VARCHAR(255),
            description TEXT,
            due_date DATE NULL,
            type VARCHAR(20),
            trash INTEGER DEFAULT 0,
            createdAt DATETIME
        )
        """,
        """
        CREATE TABLE homework_assignments (
            id INTEGER PRIMARY KEY,
            homework_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            remarks VARCHAR(255),
            points INTEGER DEFAULT 0,
            solved_file VARCHAR(255),
            is_seen INTEGER DEFAULT 0,
            createdAt DATETIME,
            updatedAt DATETIME
        )
        """,
    ]
    with engine.begin() as conn:
        for stmt in ddl:
            conn.execute(text(stmt))

        # Users: guardian of 516 (id=10), other guardian (id=11), class teacher (id=20),
        # unassigned teacher (id=21), other-school admin (id=30)
        conn.execute(
            text(
                """
                INSERT INTO users (id, name, school_id, role, status, trash) VALUES
                (10, 'Parent One', 1, 'guardian', 'active', 0),
                (11, 'Parent Two', 1, 'guardian', 'active', 0),
                (20, 'Class Teacher', 1, 'teacher', 'active', 0),
                (21, 'Other Teacher', 1, 'teacher', 'active', 0),
                (30, 'Other School Admin', 2, 'admin', 'active', 0)
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO classes (id, classname, division, school_id, trash) VALUES (100, 'Grade 7', 'A', 1, 0)"
            )
        )
        conn.execute(
            text("INSERT INTO staffs (id, user_id, school_id, class_id, trash) VALUES (1, 20, 1, 100, 0)")
        )
        conn.execute(
            text(
                """
                INSERT INTO students (id, school_id, guardian_id, class_id, reg_no, roll_number, full_name, status, trash) VALUES
                (516, 1, 10, 100, 'REG516', 16, 'Aarav Nair', 'active', 0),
                (517, 1, 11, 100, 'REG517', 17, 'Diya Menon', 'active', 0)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO subjects (id, subject_name, school_id, trash) VALUES
                (1, 'Mathematics', 1, 0),
                (2, 'Science', 1, 0)
                """
            )
        )
        # Seed homeworks in Nov 2026 (including 1 trashed homework and 1 cross-school homework)
        conn.execute(
            text(
                """
                INSERT INTO homeworks (id, school_id, teacher_id, class_id, subject_id, title, due_date, type, trash, createdAt) VALUES
                (1001, 1, 20, 100, 1, 'Fractions Practice', '2026-11-05', 'offline', 0, '2026-11-03 09:00:00'),
                (1002, 1, 20, 100, 2, 'Plant Cells', '2026-11-10', 'offline', 0, '2026-11-08 09:00:00'),
                (1003, 1, 20, 100, 1, 'Decimals Drill', '2026-11-17', 'offline', 0, '2026-11-15 09:00:00'),
                (1004, 1, 20, 100, 2, 'Light Reflection', '2026-11-19', 'offline', 0, '2026-11-17 09:00:00'),
                (1005, 1, 20, 100, 1, 'Ratios Worksheet', '2026-11-24', 'offline', 0, '2026-11-22 09:00:00'),
                (1006, 1, 20, 100, 2, 'Electric Circuits', '2026-11-26', 'offline', 0, '2026-11-24 09:00:00'),
                (1007, 1, 20, 100, 2, 'Unmarked Lab', '2026-11-27', 'offline', 0, '2026-11-25 09:00:00'),
                (1008, 1, 20, 100, 1, 'Deleted HW', '2026-11-26', 'offline', 1, '2026-11-24 09:00:00'),
                (1009, 2, 30, 100, 1, 'Other School HW', '2026-11-26', 'offline', 0, '2026-11-24 09:00:00')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO homework_assignments (id, homework_id, student_id, points, is_seen, createdAt, updatedAt) VALUES
                (1, 1001, 516, 4, 1, '2026-11-03 09:00:00', '2026-11-05 10:00:00'),
                (2, 1002, 516, 5, 1, '2026-11-08 09:00:00', '2026-11-10 10:00:00'),
                (3, 1003, 516, 4, 1, '2026-11-15 09:00:00', '2026-11-17 10:00:00'),
                (4, 1004, 516, 4, 1, '2026-11-17 09:00:00', '2026-11-19 10:00:00'),
                (5, 1005, 516, 2, 1, '2026-11-22 09:00:00', '2026-11-24 10:00:00'),
                (6, 1006, 516, 2, 1, '2026-11-24 09:00:00', '2026-11-26 10:00:00'),
                (7, 1007, 516, 0, 1, '2026-11-25 09:00:00', '2026-11-27 10:00:00'),
                (8, 1008, 516, 1, 1, '2026-11-24 09:00:00', '2026-11-26 10:00:00'),
                (9, 1009, 516, 1, 1, '2026-11-24 09:00:00', '2026-11-26 10:00:00'),
                (10, 1005, 517, 4, 1, '2026-11-22 09:00:00', '2026-11-24 10:00:00'),
                (11, 1006, 517, 5, 1, '2026-11-24 09:00:00', '2026-11-26 10:00:00')
                """
            )
        )
    return engine


@pytest.fixture()
def api_client(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("AUTH_ENABLED", "true")

    engine = _setup_test_db()
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    test_app = FastAPI()
    test_app.include_router(homework_analytics_router)

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    test_app.dependency_overrides[get_db] = _override_get_db
    return TestClient(test_app), TestingSessionLocal


def _auth_header(user_id: int, role: str, school_id: int) -> dict[str, str]:
    token = _make_hs256_jwt(
        {
            "user_id": user_id,
            "role": role,
            "school_id": school_id,
            "exp": time.time() + 3600,
        }
    )
    return {"Authorization": f"Bearer {token}"}


def test_api_weekly_historical_teacher_and_rbac(api_client):
    client, _session_factory = api_client

    parent1_headers = _auth_header(10, "guardian", 1)
    parent2_headers = _auth_header(11, "guardian", 1)
    teacher_headers = _auth_header(20, "teacher", 1)
    unassigned_teacher_headers = _auth_header(21, "teacher", 1)
    other_school_headers = _auth_header(30, "admin", 2)

    # 1. Parent 1 can access own child 516 weekly report (custom week Nov 23..29)
    r_weekly = client.get(
        "/api/analytics/homework/student/516/weekly?week_start=2026-11-23",
        headers=parent1_headers,
    )
    assert r_weekly.status_code == 200
    body = r_weekly.json()
    assert body["success"] is True
    assert body["student_id"] == 516
    assert body["student_name"] == "Aarav Nair"
    assert body["analysis_type"] == "weekly_homework_intelligence"
    assert body["period"]["start_date"] == "2026-11-23"
    assert body["period"]["end_date"] == "2026-11-29"
    assert body["period"]["timezone"] == "Asia/Kolkata"
    # Excludes trashed (1008) and other-school (1009): only 1005 (2), 1006 (2), 1007 (0 unmarked)
    assert body["data_quality"]["total_assignments"] == 3
    assert body["data_quality"]["marked_assignments"] == 2
    assert body["data_quality"]["unmarked_assignments"] == 1
    assert body["average_homework_score"] == 2.0
    assert body["homework_performance_trend"]["status"] == "declining"
    assert "weekly_summary" in body

    # 2. Parent 2 CANNOT access student 516
    assert (
        client.get("/api/analytics/homework/student/516/weekly", headers=parent2_headers).status_code
        == 403
    )

    # 3. Parent 1 CANNOT access teacher-only analytical view
    assert (
        client.get("/api/analytics/homework/student/516/teacher", headers=parent1_headers).status_code
        == 403
    )

    # 4. Assigned class teacher CAN access historical & teacher analytical views
    r_hist = client.get(
        "/api/analytics/homework/student/516/historical?start_date=2026-10-01&end_date=2026-11-29",
        headers=teacher_headers,
    )
    assert r_hist.status_code == 200
    hist_body = r_hist.json()
    assert hist_body["analysis_type"] == "historical_homework_intelligence"
    assert hist_body["data_quality"]["total_assignments"] == 7
    assert hist_body["data_quality"]["marked_assignments"] == 6
    for section_key in (
        "homework_performance_trend",
        "repeated_low_score_alert",
        "homework_consistency",
        "sudden_learning_change",
        "homework_workload",
    ):
        assert "supporting_records" not in hist_body[section_key]

    r_teacher = client.get(
        "/api/analytics/homework/student/516/teacher?start_date=2026-10-01&end_date=2026-11-29",
        headers=teacher_headers,
    )
    assert r_teacher.status_code == 200
    t_body = r_teacher.json()
    assert t_body["analysis_type"] == "teacher_homework_analytical_view"
    assert len(t_body["performance_chart_60_days"]) == 7
    assert len(t_body["insights"]) == 5
    for insight in t_body["insights"]:
        assert "what_changed" in insight
        assert "when_did_it_change" in insight
        assert "supporting_data" in insight
        assert "confidence" in insight
        assert "recommended_action" in insight
    # Verify class average for homework 1005: student 516 (2) + student 517 (4) => class avg 3.0
    hw_1005 = next(p for p in t_body["performance_chart_60_days"] if p["homework_id"] == 1005)
    assert hw_1005["student_score"] == 2.0
    assert hw_1005["class_average_score"] == 3.0

    # 5. Unassigned teacher and other-school admin are blocked (403)
    assert (
        client.get(
            "/api/analytics/homework/student/516/teacher",
            headers=unassigned_teacher_headers,
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/analytics/homework/student/516/historical",
            headers=other_school_headers,
        ).status_code
        == 403
    )

    # 6. Invalid date format returns 400
    assert (
        client.get(
            "/api/analytics/homework/student/516/historical?start_date=not-a-date",
            headers=teacher_headers,
        ).status_code
        == 400
    )
