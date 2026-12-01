# Monthly Teacher Performance Scoring System — Documentation

## 1. Overview

This module adds an auditable, anti-manipulation **Monthly Teacher Performance Scoring System** to the `Acadobs AI Engine` FastAPI service, storing monthly performance snapshots in `teacher_performance_scores` and reusing existing Acadobs MySQL tables, SQLAlchemy connection pooling, and JWT authentication.

Key properties:
- **Canonical Teacher Identity**: `users.id` where `users.role = 'teacher'`, `users.status = 'active'`, and `(users.trash IS NULL OR users.trash = 0)`, strictly scoped to `users.school_id`.
- **Monthly Reporting Period**: `period_start` = first day of `score_month`, `period_end` = last day of `score_month`.
- **Idempotent UPSERT Snapshots**: `UNIQUE (school_id, teacher_id, academic_year, score_month)` ensures reruns and manual recalculations never create duplicate rows and preserve historical months.
- **Fair Missing-Data Policy**: Unavailable/non-applicable components store `NULL` (never `0`) and are excluded from the denominator so remaining effective weights sum to `1.00` (100%). When available base weights fall below `0.15`, `calculation_status = 'insufficient_data'`, `overall_score = NULL`, and `rank_in_school = NULL`.

---

## 2. Database Schema & Migrations

Applied via [`migrations/002_create_teacher_performance_scores.sql`](../migrations/002_create_teacher_performance_scores.sql):
1. **`teacher_performance_scores`**: Stores monthly component scores (`DECIMAL(6,2)`), weighted contributions (`DECIMAL(6,2)`), `overall_score`, `effective_weights` (JSON), `component_availability` (JSON), `component_details` (JSON), `rank_in_school`, `calculation_status`, `calculation_version`, and `calculated_at`.
2. **`duty_assignments.completed_at`** (nullable `DATETIME`): Added safely with `BEFORE INSERT` and `BEFORE UPDATE` triggers (`trg_duty_assignments_before_insert`, `trg_duty_assignments_before_update`):
   - Automatically sets `completed_at = CURRENT_TIMESTAMP` when `status` first transitions to `'completed'`.
   - Preserves `OLD.completed_at` on subsequent unrelated edits while `status = 'completed'`.
   - Clears `completed_at = NULL` if a completed duty is reopened to `'pending'` or `'in_progress'`.
   - For historical rows where `completed_at IS NULL`, scoring falls back to `updatedAt` and records `timing_fallback_used = true` in `component_details.duty`.
3. **`achievements.class_id`** (nullable `INT`, FK to `classes.id`): Allows direct class-level achievement attribution without requiring student rows.

---

## 3. Scoring Formula & Component Rules

Overall formula (configured in [`app/config/teacher_scoring_config.py`](../app/config/teacher_scoring_config.py)):

$$\text{Teacher Score} = \text{Academic} \times 0.25 + \text{Homework} \times 0.15 + \text{Attendance} \times 0.05 + \text{StudentProgress} \times 0.10 + \text{ParentCommunication} \times 0.10 + \text{ProfessionalAttendance} \times 0.10 + \text{Duty} \times 0.10 + \text{Achievement} \times 0.10 + \text{AppEngagement} \times 0.05$$

When only a subset of components with total configured weight $W_{\text{avail}} \ge 0.15$ is available:

$$\text{Overall Score} = \frac{\sum_{i \in \text{available}} (\text{Score}_i \times w_i)}{W_{\text{avail}}}$$

### Component Breakdown

| Component | Base Weight | Source Tables & Rules |
|---|---:|---|
| **A. Academic & Assessment Responsibilities** | **25%** | `internal_marks` (`recorded_by`), `marks`, `exam_timetables`. Sub-metrics: Completeness (40%), Accuracy (20%), Timeliness (20%, 7-day/14-day grace), Exam Fulfillment (20% against teacher's assigned `timetables`/`staffs` standard+subject). Deduplicates repeated assessments and marks; ignores trashed exams/records. |
| **B. Homework Management** | **15%** | `homeworks` (`teacher_id`), `homework_assignments`. Sub-metrics: Targeting (25%), Timeliness (25%), Review/Checking (35%: `points > 0` or `remarks` on submitted `solved_file` / offline homework), Alignment (15% against assigned classes/subjects). **`is_seen` is strictly ignored.** |
| **C. Attendance Management** | **5%** | `attendance` (`teacher_id`), `attendance_marked`. Sub-metrics: Completeness (45%), Timeliness (35%: same-day 100, +1 day 75, later 50), Coverage (20% vs active school days). Measures marking responsibility, not student attendance %. Deduplicates `(class_id, date, period, subject_id)`. |
| **D. Student Progress Monitoring** | **10%** | `student_competency_assessments` (`recorded_by`), `student_co_scholastic_assessments` (`recorded_by`). Sub-metrics: Student Coverage (40%), Indicator/Area Completeness (35%), Documentation Quality (25%: valid rating/score + meaningful remarks). Deduplicates per `(student_id, exam_id, indicator_id/area_id)`. |
| **E. Parent Communication** | **10%** | `messages` (excluding automated `type = 'parent_notes'`), `parent_notes` (`recorded_by`), `parent_note_students`. Sub-metrics: Query Response Rate (45%), Response Timeliness (30%: ≤24h 100, ≤48h 75, ≤72h 50, >72h 25), Documentation Quality (25%). Marked **unavailable** if no parent communication history exists. |
| **F. Professional Attendance** | **10%** | `staff_attendance` (`staff_id = users.id`), `leave_requests`, `schools.teacher_check_in_time`. Presence (75%: Present 1.0, Late 0.85, Half Day 0.50; approved leaves excluded from denominator) + Punctuality (25%: check-in vs `teacher_check_in_time` + 10 min grace). Blank statuses and missing rows are never counted as absences. |
| **G. Assigned Duty Completion** | **10%** | `duties`, `duty_assignments` (`staff_id = users.id`; **`duties.recorded_by` never used**). Policy: Completed ≤ deadline = `100`; Completed > deadline = `70`; Pending/in-progress before deadline = **Excluded**; Pending/in-progress after deadline = `0`. Excludes trashed duties/assignments. |
| **H. Achievement Recording** | **10%** | `achievements` (`recorded_by = users.id`), `student_achievement`. Counts each unique valid achievement **once** (never multiplied by student count); supports `class_id` class-level achievements; excludes admin-created and trashed records. Scores documentation quality (core metadata 40, description 20, awarding body 15, class/student linkage 20, proof/remarks 5). |
| **I. Application Engagement** | **5%** | Derived from meaningful validated activities: Active Day Consistency (45%, distinct active dates), Domain Adoption (35%, fraction of applicable workflow domains used), Task Responsiveness (20%, resolved duties/queries/homework reviews). Never rewards login frequency or single-day volume spam. |

---

## 4. Ranking & Comparison Fairness

- **School Isolation**: Teachers are ranked strictly within their own `school_id` (`rank_in_school`).
- **Comparison Groups**: Teachers are also grouped by responsibility profile (`homeroom_and_subject`, `homeroom_only`, `subject_teacher`, `general_teacher`) with `rank_in_comparison_group` stored in `component_details.workload`.
- **Competition Ranking**: Tied `overall_score` values receive identical ranks (`1, 2, 2, 4`).
- **Insufficient Data**: Teachers with `calculation_status = 'insufficient_data'` receive `rank_in_school = NULL`.

---

## 5. Monthly Scheduler Configuration

Configured in [`app/services/teacher_performance_scoring/scheduler.py`](../app/services/teacher_performance_scoring/scheduler.py) and started in [`app/main.py`](../app/main.py):
- **Schedule**: Day `1` of every month at `00:20` in `Asia/Kolkata` (`TEACHER_PERFORMANCE_SCHEDULER_TIMEZONE`).
- **Target Window**: Automatically resolves the previous calendar month (`previous_month_first_day`).
- **Concurrency Safety**: Protected by MySQL `GET_LOCK` (`acadobs:monthly_teacher_perf:{YYYY-MM-01}`) and logged in `performance_scoring_job_runs`.

---

## 6. REST API Endpoints

All endpoints require Bearer JWT authentication (`get_current_user`).

| Endpoint | Roles Permitted | Purpose |
|---|---|---|
| `GET /api/v1/schools/{school_id}/teacher-performance` | `superadmin`, own-school `admin`, or own-school `staff`/`teacher` with `teachers`/`reports`/`aiAnalytics` permission | Paginated school-wide listing with `search`, `score_month`, `academic_year`, `class_id`, `subject_id`, `calculation_status`, `sort_by`, `sort_order`. |
| `GET /api/v1/teachers/{teacher_id}/performance-score` | `superadmin`, own-school `admin`, own `teacher` (`user_id == teacher_id`), or permitted own-school `staff` | Dashboard-ready snapshot with 9 component breakdowns, duty summary, deduction reasons, unavailable components, audit details, and monthly history. |
| `GET /api/v1/teachers/{teacher_id}/performance-history` | Same as above | Chronological monthly snapshots, score deltas, and trend summary. |
| `POST /api/v1/schools/{school_id}/teacher-performance/recalculate` | `superadmin` (any school), `admin` (own school only) | Manual recalculation for all eligible teachers or selected `teacher_ids` for a validated `score_month`. |

---

## 7. Known Source Data Limitations

1. **Historical `duty_assignments.completed_at`**: Pre-migration completed duties have `completed_at = NULL`. For those legacy records, `updatedAt` is used as a documented fallback (`timing_fallback_used = true`) and should not be treated as exact historical completion timing.
2. **Legacy `internal_marks.recorded_by` / `attendance.teacher_id`**: If any legacy rows have `NULL` attribution, the scorer does not invent teacher ownership and omits them from individual teacher attribution.
3. **Schools missing `education_year_start`**: When `schools.education_year_start` and `exams.education_year` are both absent, the resolver falls back to an April–March academic year label (`calendar_fallback`) so monthly teacher snapshots still compute without error.
