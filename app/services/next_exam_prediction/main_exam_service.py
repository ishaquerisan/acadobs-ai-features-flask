"""Main/Term Examination Identification Service.

Identifies the latest valid Main/Term examination for a student and subject:
- Requires `exam_id IS NOT NULL`
- Validates `internal_name` against configurable Main/Term keywords
- Excludes deleted/invalid records and respects `absent_mark_policy`
- Deduplicates by `internal_id`
- Sorts chronologically by examination date and selects `latest_main_exam`
- Normalizes marks to percentage: `(marks_obtained / max_marks) * 100`
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.config.next_exam_prediction_config import NextExamPredictionConfig
from app.services.next_exam_prediction.marks_repository import parse_date_safe


def safe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        num = float(value)
        if num != num:  # NaN guard
            return None
        return num
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class BaselineMainExam:
    """Latest valid Main/Term examination selected as the prediction baseline."""

    exam_id: int
    internal_mark_id: int
    internal_name: str
    exam_name: Optional[str]
    exam_date: date
    marks_obtained: float
    max_marks: float
    normalized_percentage: float
    subject_id: int
    subject_name: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exam_id": self.exam_id,
            "internal_mark_id": self.internal_mark_id,
            "internal_name": self.internal_name,
            "exam_name": self.exam_name,
            "exam_date": self.exam_date.isoformat(),
            "marks_obtained": round(self.marks_obtained, 2),
            "max_marks": round(self.max_marks, 2),
            "normalized_percentage": round(self.normalized_percentage, 2),
        }


@dataclass(frozen=True)
class MainExamSelectionResult:
    """Result of scanning a student's subject marks for Main/Term baseline exams."""

    latest_main_exam: Optional[BaselineMainExam]
    all_main_exams: List[BaselineMainExam]
    invalid_records_ignored: int = 0
    absent_excluded_count: int = 0
    non_main_exam_linked_count: int = 0


def deduplicate_mark_rows(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Deduplicate student mark rows by `internal_id`, keeping the latest `mark_id`."""
    deduped: Dict[int, Mapping[str, Any]] = {}
    for row in rows:
        internal_id = row.get("internal_id")
        if internal_id is None:
            continue
        iid = int(internal_id)
        existing = deduped.get(iid)
        if existing is None or int(row.get("mark_id") or 0) >= int(existing.get("mark_id") or 0):
            deduped[iid] = row
    return list(deduped.values())


def extract_valid_mark_values(
    row: Mapping[str, Any],
    config: NextExamPredictionConfig,
) -> tuple[Optional[float], Optional[float], str]:
    """
    Validate and extract `(marks_obtained, max_marks, status_code)` from a mark row.

    Returns `status_code` in: `'valid'`, `'absent_excluded'`, `'invalid'`.
    """
    max_marks = safe_float(row.get("max_marks"))
    if max_marks is None or max_marks <= 0:
        return None, None, "invalid"

    status_str = str(row.get("mark_status") or "").strip().lower()
    if status_str == "present":
        obtained = safe_float(row.get("marks_obtained"))
        if obtained is None or obtained < 0 or obtained > max_marks:
            return None, None, "invalid"
        return obtained, max_marks, "valid"

    if status_str == "absent":
        if config.absent_mark_policy == "zero":
            return 0.0, max_marks, "valid"
        return None, None, "absent_excluded"

    return None, None, "invalid"


def identify_latest_main_exam(
    subject_mark_rows: Sequence[Mapping[str, Any]],
    config: NextExamPredictionConfig,
    as_of_date: Optional[date] = None,
) -> MainExamSelectionResult:
    """
    Identify all valid Main/Term examinations for a student+subject and select the latest one.

    Rules:
    - Requires `exam_id IS NOT NULL`
    - Requires `config.is_main_term_exam(exam_id, internal_name)` to be True
    - Excludes trashed/future/invalid/absent (per policy) marks
    - Sorts by `(exam_date, internal_mark_id)` ascending and picks the last record
    """
    deduped = deduplicate_mark_rows(subject_mark_rows)
    valid_main_exams: List[BaselineMainExam] = []
    invalid_ignored = 0
    absent_excluded = 0
    non_main_exam_linked = 0

    for row in deduped:
        exam_id_raw = row.get("exam_id")
        if exam_id_raw is None:
            continue

        exam_id = int(exam_id_raw)
        internal_name = str(row.get("internal_name") or "").strip()

        if not config.is_main_term_exam(exam_id, internal_name):
            non_main_exam_linked += 1
            continue

        exam_date = parse_date_safe(row.get("assessment_date"))
        if exam_date is None:
            invalid_ignored += 1
            continue

        if as_of_date is not None and exam_date > as_of_date:
            continue

        obtained, max_marks, status_code = extract_valid_mark_values(row, config)
        if status_code == "absent_excluded":
            absent_excluded += 1
            continue
        if status_code != "valid" or obtained is None or max_marks is None:
            invalid_ignored += 1
            continue

        normalized_pct = (obtained / max_marks) * 100.0
        valid_main_exams.append(
            BaselineMainExam(
                exam_id=exam_id,
                internal_mark_id=int(row["internal_id"]),
                internal_name=internal_name,
                exam_name=(
                    str(row["exam_name"]).strip()
                    if row.get("exam_name") is not None and str(row["exam_name"]).strip()
                    else None
                ),
                exam_date=exam_date,
                marks_obtained=obtained,
                max_marks=max_marks,
                normalized_percentage=normalized_pct,
                subject_id=int(row["subject_id"]),
                subject_name=(
                    str(row["subject_name"]).strip()
                    if row.get("subject_name") is not None and str(row["subject_name"]).strip()
                    else None
                ),
            )
        )

    valid_main_exams.sort(key=lambda item: (item.exam_date, item.internal_mark_id))
    latest = valid_main_exams[-1] if valid_main_exams else None

    return MainExamSelectionResult(
        latest_main_exam=latest,
        all_main_exams=valid_main_exams,
        invalid_records_ignored=invalid_ignored,
        absent_excluded_count=absent_excluded,
        non_main_exam_linked_count=non_main_exam_linked,
    )
