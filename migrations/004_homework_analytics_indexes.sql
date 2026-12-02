-- Optional Performance Indexes for Homework Intelligence Analytics
-- Verified against existing Acadobs MySQL indexes via `SHOW INDEX`:
-- - `homework_assignments` currently has single-column indexes on `student_id` and `homework_id`.
-- - `homeworks` currently has single-column indexes on `school_id`, `trash`, etc., but no composite
--   `(school_id, trash, due_date)` index.
--
-- These non-breaking composite indexes accelerate:
-- 1. Per-student 60-day and weekly homework lookups (`fetch_student_homework_records`).
-- 2. Class-wide marked score averages per homework (`fetch_class_homework_averages`).

-- Accelerate student homework lookup joined to `homeworks`
CREATE INDEX idx_ha_student_homework_id
    ON homework_assignments (student_id, homework_id, id);

-- Accelerate class average lookup per homework_id filtering on valid points
CREATE INDEX idx_ha_homework_points_student
    ON homework_assignments (homework_id, points, student_id);

-- Accelerate school + non-trashed + due_date range filtering on `homeworks`
CREATE INDEX idx_homeworks_school_trash_due
    ON homeworks (school_id, trash, due_date);
