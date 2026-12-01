-- ============================================================================
-- Migration 003: Student Career Paths Table, Indexes & Foreign Keys
-- Target RDBMS: MySQL 8.0+ (InnoDB, utf8mb4)
-- Safe & idempotent: creates `student_career_paths` if missing and ensures
-- indexes and foreign keys exist on pre-existing installations without data loss.
-- ============================================================================

CREATE TABLE IF NOT EXISTS student_career_paths (
    id INT NOT NULL AUTO_INCREMENT,
    student_id INT NOT NULL,
    school_id INT NULL,
    career_data LONGTEXT NOT NULL COMMENT 'AI-generated career path and top 10 jobs JSON payload',
    generated_at DATETIME NOT NULL,
    createdAt DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updatedAt DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

    PRIMARY KEY (id),
    UNIQUE KEY uq_scp_student_id (student_id),
    KEY idx_student_career_student_id (student_id),
    KEY idx_student_career_school_id (school_id),
    KEY idx_student_career_generated_at (generated_at),

    CONSTRAINT fk_scp_student
        FOREIGN KEY (student_id) REFERENCES students (id)
        ON UPDATE CASCADE ON DELETE CASCADE,
    CONSTRAINT fk_scp_school
        FOREIGN KEY (school_id) REFERENCES schools (id)
        ON UPDATE CASCADE ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


-- Safe idempotent index additions for pre-existing tables created without them
SET @scp_school_idx_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'student_career_paths'
      AND INDEX_NAME = 'idx_student_career_school_id'
);
SET @scp_school_idx_sql := IF(
    @scp_school_idx_exists = 0,
    'ALTER TABLE student_career_paths ADD INDEX idx_student_career_school_id (school_id)',
    'SELECT 1'
);
PREPARE scp_school_idx_stmt FROM @scp_school_idx_sql;
EXECUTE scp_school_idx_stmt;
DEALLOCATE PREPARE scp_school_idx_stmt;

SET @scp_gen_idx_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'student_career_paths'
      AND INDEX_NAME = 'idx_student_career_generated_at'
);
SET @scp_gen_idx_sql := IF(
    @scp_gen_idx_exists = 0,
    'ALTER TABLE student_career_paths ADD INDEX idx_student_career_generated_at (generated_at)',
    'SELECT 1'
);
PREPARE scp_gen_idx_stmt FROM @scp_gen_idx_sql;
EXECUTE scp_gen_idx_stmt;
DEALLOCATE PREPARE scp_gen_idx_stmt;


-- Safe idempotent foreign key additions for pre-existing tables
SET @scp_student_fk_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'student_career_paths'
      AND CONSTRAINT_NAME = 'fk_scp_student'
      AND CONSTRAINT_TYPE = 'FOREIGN KEY'
);
SET @scp_student_fk_sql := IF(
    @scp_student_fk_exists = 0,
    'ALTER TABLE student_career_paths ADD CONSTRAINT fk_scp_student FOREIGN KEY (student_id) REFERENCES students (id) ON UPDATE CASCADE ON DELETE CASCADE',
    'SELECT 1'
);
PREPARE scp_student_fk_stmt FROM @scp_student_fk_sql;
EXECUTE scp_student_fk_stmt;
DEALLOCATE PREPARE scp_student_fk_stmt;

SET @scp_school_fk_exists := (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'student_career_paths'
      AND CONSTRAINT_NAME = 'fk_scp_school'
      AND CONSTRAINT_TYPE = 'FOREIGN KEY'
);
SET @scp_school_fk_sql := IF(
    @scp_school_fk_exists = 0,
    'ALTER TABLE student_career_paths ADD CONSTRAINT fk_scp_school FOREIGN KEY (school_id) REFERENCES schools (id) ON UPDATE CASCADE ON DELETE SET NULL',
    'SELECT 1'
);
PREPARE scp_school_fk_stmt FROM @scp_school_fk_sql;
EXECUTE scp_school_fk_stmt;
DEALLOCATE PREPARE scp_school_fk_stmt;
