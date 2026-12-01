-- ============================================================================
-- Migration 002: Monthly Teacher Performance Scoring & Safe Schema Extensions
-- Target RDBMS: MySQL 8.0+ (InnoDB, utf8mb4)
-- Safe & idempotent: creates teacher_performance_scores and safely adds
-- nullable tracking columns (`duty_assignments.completed_at`, `achievements.class_id`).
-- ============================================================================

CREATE TABLE IF NOT EXISTS teacher_performance_scores (
    id BIGINT NOT NULL AUTO_INCREMENT,
    school_id INT NOT NULL,
    teacher_id INT NOT NULL COMMENT 'References users.id where role = teacher',
    academic_year VARCHAR(255) NOT NULL,
    score_month DATE NOT NULL COMMENT 'First day of the month represented by the snapshot (e.g., 2026-10-01)',
    period_start DATE NULL COMMENT 'Calculation start date',
    period_end DATE NULL COMMENT 'Calculation end date',

    -- Component scores (each normalized 0.00 - 100.00; NULL when unavailable/not applicable)
    academic_score DECIMAL(6, 2) NULL,
    homework_score DECIMAL(6, 2) NULL,
    attendance_score DECIMAL(6, 2) NULL,
    student_progress_score DECIMAL(6, 2) NULL,
    parent_communication_score DECIMAL(6, 2) NULL,
    professional_attendance_score DECIMAL(6, 2) NULL,
    duty_score DECIMAL(6, 2) NULL,
    achievement_score DECIMAL(6, 2) NULL,
    app_engagement_score DECIMAL(6, 2) NULL,

    -- Weighted contributions (component_score * effective_weight)
    academic_contribution DECIMAL(6, 2) NULL,
    homework_contribution DECIMAL(6, 2) NULL,
    attendance_contribution DECIMAL(6, 2) NULL,
    student_progress_contribution DECIMAL(6, 2) NULL,
    parent_communication_contribution DECIMAL(6, 2) NULL,
    professional_attendance_contribution DECIMAL(6, 2) NULL,
    duty_contribution DECIMAL(6, 2) NULL,
    achievement_contribution DECIMAL(6, 2) NULL,
    app_engagement_contribution DECIMAL(6, 2) NULL,

    -- Overall score, transparency metadata, and ranking
    overall_score DECIMAL(6, 2) NULL,
    effective_weights JSON NULL COMMENT 'Configured and effective normalized component weights applied',
    component_availability JSON NULL COMMENT 'Per-component availability, eligibility, and missing-data reasons',
    component_details JSON NULL COMMENT 'Per-component counts, duty metrics, deduction reasons, and audit details',
    rank_in_school INT NULL COMMENT 'Competition rank within school comparison group',
    calculation_status VARCHAR(30) NOT NULL DEFAULT 'completed' COMMENT 'completed | insufficient_data | failed',
    calculation_version VARCHAR(30) NULL,
    calculated_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

    PRIMARY KEY (id),

    -- Prevent duplicate snapshots for the same teacher, school, academic year, and month
    UNIQUE KEY uq_tps_school_teacher_year_month (school_id, teacher_id, academic_year, score_month),

    -- Query performance indexes
    KEY idx_tps_school_id (school_id),
    KEY idx_tps_teacher_id (teacher_id),
    KEY idx_tps_academic_year (academic_year),
    KEY idx_tps_score_month (score_month),
    KEY idx_tps_school_month (school_id, score_month),
    KEY idx_tps_school_overall (school_id, overall_score),
    KEY idx_tps_school_year_month_status (school_id, academic_year, score_month, calculation_status),

    CONSTRAINT fk_tps_school
        FOREIGN KEY (school_id) REFERENCES schools (id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT fk_tps_teacher
        FOREIGN KEY (teacher_id) REFERENCES users (id)
        ON UPDATE CASCADE ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


-- Safe nullable migration: add `completed_at` to `duty_assignments` if missing
SET @da_col_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'duty_assignments'
      AND COLUMN_NAME = 'completed_at'
);
SET @da_col_sql := IF(
    @da_col_exists = 0,
    'ALTER TABLE duty_assignments ADD COLUMN completed_at DATETIME NULL AFTER status',
    'SELECT 1'
);
PREPARE da_col_stmt FROM @da_col_sql;
EXECUTE da_col_stmt;
DEALLOCATE PREPARE da_col_stmt;

-- Safe triggers so `duty_assignments.completed_at` is managed consistently even by external writers
DROP TRIGGER IF EXISTS trg_duty_assignments_before_insert;
CREATE TRIGGER trg_duty_assignments_before_insert
BEFORE INSERT ON duty_assignments
FOR EACH ROW
SET NEW.completed_at = IF(NEW.status = 'completed' AND NEW.completed_at IS NULL, CURRENT_TIMESTAMP, NEW.completed_at);

DROP TRIGGER IF EXISTS trg_duty_assignments_before_update;
CREATE TRIGGER trg_duty_assignments_before_update
BEFORE UPDATE ON duty_assignments
FOR EACH ROW
SET NEW.completed_at = CASE
    WHEN NEW.status = 'completed' AND OLD.status <> 'completed' THEN COALESCE(NEW.completed_at, CURRENT_TIMESTAMP)
    WHEN NEW.status <> 'completed' AND OLD.status = 'completed' THEN NULL
    WHEN NEW.status = 'completed' AND OLD.status = 'completed' THEN COALESCE(OLD.completed_at, NEW.completed_at)
    ELSE NEW.completed_at
END;


-- Safe nullable migration: add optional `class_id` to `achievements` for direct class-level achievements
SET @ach_col_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'achievements'
      AND COLUMN_NAME = 'class_id'
);
SET @ach_col_sql := IF(
    @ach_col_exists = 0,
    'ALTER TABLE achievements ADD COLUMN class_id INT NULL AFTER school_id',
    'SELECT 1'
);
PREPARE ach_col_stmt FROM @ach_col_sql;
EXECUTE ach_col_stmt;
DEALLOCATE PREPARE ach_col_stmt;

SET @ach_idx_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'achievements'
      AND INDEX_NAME = 'idx_achievements_class_id'
);
SET @ach_idx_sql := IF(
    @ach_idx_exists = 0,
    'ALTER TABLE achievements ADD INDEX idx_achievements_class_id (class_id)',
    'SELECT 1'
);
PREPARE ach_idx_stmt FROM @ach_idx_sql;
EXECUTE ach_idx_stmt;
DEALLOCATE PREPARE ach_idx_stmt;

SET @ach_fk_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'achievements'
      AND CONSTRAINT_NAME = 'fk_achievements_class'
      AND CONSTRAINT_TYPE = 'FOREIGN KEY'
);
SET @ach_fk_sql := IF(
    @ach_fk_exists = 0,
    'ALTER TABLE achievements ADD CONSTRAINT fk_achievements_class FOREIGN KEY (class_id) REFERENCES classes (id) ON UPDATE CASCADE ON DELETE SET NULL',
    'SELECT 1'
);
PREPARE ach_fk_stmt FROM @ach_fk_sql;
EXECUTE ach_fk_stmt;
DEALLOCATE PREPARE ach_fk_stmt;
