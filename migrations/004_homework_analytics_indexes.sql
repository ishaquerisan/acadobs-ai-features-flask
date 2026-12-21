-- Optional Performance Indexes for Homework Intelligence Analytics
-- Idempotent: safely skips indexes that already exist.

-- 1. Accelerate student homework lookup joined to `homeworks`
SET @idx1_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'homework_assignments'
      AND INDEX_NAME = 'idx_ha_student_homework_id'
);
SET @idx1_sql := IF(
    @idx1_exists = 0,
    'CREATE INDEX idx_ha_student_homework_id ON homework_assignments (student_id, homework_id, id)',
    'SELECT 1'
);
PREPARE idx1_stmt FROM @idx1_sql;
EXECUTE idx1_stmt;
DEALLOCATE PREPARE idx1_stmt;

-- 2. Accelerate class average lookup per homework_id filtering on valid points
SET @idx2_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'homework_assignments'
      AND INDEX_NAME = 'idx_ha_homework_points_student'
);
SET @idx2_sql := IF(
    @idx2_exists = 0,
    'CREATE INDEX idx_ha_homework_points_student ON homework_assignments (homework_id, points, student_id)',
    'SELECT 1'
);
PREPARE idx2_stmt FROM @idx2_sql;
EXECUTE idx2_stmt;
DEALLOCATE PREPARE idx2_stmt;

-- 3. Accelerate school + non-trashed + due_date range filtering on `homeworks`
SET @idx3_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'homeworks'
      AND INDEX_NAME = 'idx_homeworks_school_trash_due'
);
SET @idx3_sql := IF(
    @idx3_exists = 0,
    'CREATE INDEX idx_homeworks_school_trash_due ON homeworks (school_id, trash, due_date)',
    'SELECT 1'
);
PREPARE idx3_stmt FROM @idx3_sql;
EXECUTE idx3_stmt;
DEALLOCATE PREPARE idx3_stmt;
