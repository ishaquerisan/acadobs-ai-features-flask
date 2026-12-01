"""Component E: Parent Communication Scoring (10% base weight).

Evaluates documented teacher-parent interactions from:
- `messages` (direct guardian <-> teacher chats, strictly excluding automated `type = 'parent_notes'`
  duplicates so parent notes are never double-counted).
- `parent_notes` + `parent_note_students` (`recorded_by = teacher_id`).

Sub-metrics:
- Query Response Rate (45%): fraction of incoming guardian message turns answered by the teacher.
- Response Timeliness (30%): reply latency (<=24h: 100, <=48h: 75, <=72h: 50, >72h: 25).
- Documentation Quality (25%): completeness of `parent_notes` (title, content, student linkage/attachment)
  and meaningful direct chat messages.

Fairness rules:
- Never assumes a message was read or resolved from `is_seen` or `status`.
- Never counts automated system/parent_note push messages as separate chat replies.
- If a teacher has no parent queries, no outbound parent messages, and no parent notes in the
  period, marks Parent Communication as unavailable (`None`) rather than assigning zero.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config.teacher_scoring_config import TeacherScoringConfig
from app.services.teacher_performance_scoring.common import (
    TeacherAssignmentContext,
    combine_weighted_submetrics,
    to_date,
    to_datetime,
)


@dataclass(frozen=True)
class TeacherParentCommResult:
    available: bool
    score: Optional[float]
    parent_queries_count: int = 0
    responded_queries_count: int = 0
    outbound_messages_count: int = 0
    parent_notes_count: int = 0
    query_response_rate_score: Optional[float] = None
    response_timeliness_score: Optional[float] = None
    documentation_quality_score: Optional[float] = None
    effective_metric_weights: Dict[str, float] = field(default_factory=dict)
    active_dates: Set[date] = field(default_factory=set)
    deduction_reasons: List[str] = field(default_factory=list)
    reason: Optional[str] = None


def calculate_teacher_parent_comm_score(
    teacher_id: int,
    chat_messages: Sequence[Mapping[str, Any]],
    parent_notes: Sequence[Mapping[str, Any]],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> TeacherParentCommResult:
    """Pure deterministic computation of Component E for one teacher."""
    if not chat_messages and not parent_notes:
        return TeacherParentCommResult(
            available=False,
            score=None,
            reason="no_parent_communication_history",
        )

    # Group direct chat messages by chat_id (exclude type='parent_notes' already filtered in SQL, also guard here)
    by_chat: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    active_dates: Set[date] = set()
    doc_quality_vals: List[float] = []
    outbound_messages_count = 0

    for msg in chat_messages:
        mtype = str(msg.get("type") or "msg").strip().lower()
        if mtype == "parent_notes":
            continue
        chat_id = int(msg["chat_id"])
        by_chat[chat_id].append(msg)

        created_dt = to_datetime(msg.get("created_at"))
        sender_id = int(msg["sender_id"])
        if sender_id == teacher_id and created_dt is not None:
            if period_start <= created_dt.date() <= period_end:
                outbound_messages_count += 1
                active_dates.add(created_dt.date())
                text_body = str(msg.get("message") or "").strip()
                has_media = bool(str(msg.get("media_url") or "").strip())
                if len(text_body) >= 5 or has_media:
                    doc_quality_vals.append(100.0)
                elif text_body:
                    doc_quality_vals.append(50.0)

    # Evaluate guardian query turns within [period_start, period_end] and teacher responses
    total_queries = 0
    responded_queries = 0
    timeliness_vals: List[float] = []

    for msgs in by_chat.values():
        msgs_sorted = sorted(
            msgs,
            key=lambda m: (
                to_datetime(m.get("created_at")) or datetime.min,
                int(m["message_id"]),
            ),
        )
        # Collapse consecutive guardian messages before a teacher reply into one query turn
        pending_query_dt: Optional[datetime] = None
        for m in msgs_sorted:
            sender_id = int(m["sender_id"])
            sender_role = str(m.get("sender_role") or "").strip().lower()
            cdt = to_datetime(m.get("created_at"))
            if cdt is None:
                continue

            if sender_id != teacher_id and sender_role == "guardian":
                if period_start <= cdt.date() <= period_end and pending_query_dt is None:
                    pending_query_dt = cdt
            elif sender_id == teacher_id and pending_query_dt is not None:
                total_queries += 1
                responded_queries += 1
                delay_hours = max(0.0, (cdt - pending_query_dt).total_seconds() / 3600.0)
                if delay_hours <= config.communication_fast_reply_hours:
                    timeliness_vals.append(100.0)
                elif delay_hours <= config.communication_moderate_reply_hours:
                    timeliness_vals.append(75.0)
                elif delay_hours <= config.communication_slow_reply_hours:
                    timeliness_vals.append(50.0)
                else:
                    timeliness_vals.append(25.0)
                pending_query_dt = None

        if pending_query_dt is not None:
            # Query arrived inside the period and received no teacher reply
            total_queries += 1

    # Evaluate parent_notes documentation quality
    unique_notes: Dict[int, Mapping[str, Any]] = {}
    for note in parent_notes:
        unique_notes[int(note["note_id"])] = note

    for note in unique_notes.values():
        dt = to_date(note.get("created_at"))
        if dt is not None:
            active_dates.add(dt)
        title = str(note.get("note_title") or "").strip()
        content = str(note.get("note_content") or "").strip()
        has_attachment = bool(str(note.get("note_attachment") or "").strip())
        linked_students = int(note.get("linked_student_count") or 0)

        note_quality = 0.0
        if len(title) >= 3:
            note_quality += 35.0
        if len(content) >= 10:
            note_quality += 40.0
        elif len(content) >= 3:
            note_quality += 20.0
        if linked_students > 0 or has_attachment:
            note_quality += 25.0
        doc_quality_vals.append(min(note_quality, 100.0))

    if total_queries == 0 and outbound_messages_count == 0 and not unique_notes:
        return TeacherParentCommResult(
            available=False,
            score=None,
            reason="no_parent_communication_history",
        )

    query_response_rate_score = (
        round((responded_queries / total_queries) * 100.0, 2) if total_queries > 0 else None
    )
    response_timeliness_score = (
        round(sum(timeliness_vals) / len(timeliness_vals), 2) if timeliness_vals else None
    )
    documentation_quality_score = (
        round(sum(doc_quality_vals) / len(doc_quality_vals), 2) if doc_quality_vals else None
    )

    combined, eff_weights = combine_weighted_submetrics(
        {
            "query_response_rate": query_response_rate_score,
            "response_timeliness": response_timeliness_score,
            "documentation_quality": documentation_quality_score,
        },
        config.communication_metric_weights,
    )

    reasons: List[str] = []
    unanswered = total_queries - responded_queries
    if unanswered > 0:
        reasons.append(f"{unanswered} parent message(s) had no recorded teacher response.")
    if response_timeliness_score is not None and response_timeliness_score < 100.0:
        reasons.append(
            f"Some parent queries were answered after the {int(config.communication_fast_reply_hours)}h target window."
        )
    if documentation_quality_score is not None and documentation_quality_score < 100.0:
        reasons.append("Some parent notes or messages had minimal content or missing student linkage.")

    return TeacherParentCommResult(
        available=combined is not None,
        score=combined,
        parent_queries_count=total_queries,
        responded_queries_count=responded_queries,
        outbound_messages_count=outbound_messages_count,
        parent_notes_count=len(unique_notes),
        query_response_rate_score=query_response_rate_score,
        response_timeliness_score=response_timeliness_score,
        documentation_quality_score=documentation_quality_score,
        effective_metric_weights=eff_weights,
        active_dates=active_dates,
        deduction_reasons=reasons,
        reason=None if combined is not None else "no_valid_communication_metrics",
    )


def fetch_and_calculate_teacher_parent_comm_scores(
    db: Session,
    school_id: int,
    teacher_contexts: Mapping[int, TeacherAssignmentContext],
    period_start: date,
    period_end: date,
    config: TeacherScoringConfig,
) -> Dict[int, TeacherParentCommResult]:
    """Bulk-fetch direct guardian<->teacher messages and parent_notes for all school teachers."""
    teacher_ids = list(teacher_contexts.keys())
    if not teacher_ids:
        return {}

    teacher_id_set = set(teacher_ids)
    # Include brief post-period reply grace window so end-of-month queries replied on day 1-3 next month count
    reply_grace_days = max(1, int(config.communication_slow_reply_hours // 24) + 1)
    window_start = datetime.combine(period_start, datetime.min.time())
    window_end = datetime.combine(period_end + timedelta(days=reply_grace_days), datetime.max.time())

    msg_rows = db.execute(
        text(
            """
            SELECT
                m.id AS message_id,
                m.chat_id,
                m.sender_id,
                m.receiver_id,
                m.message,
                m.mediaUrl AS media_url,
                m.type,
                m.createdAt AS created_at,
                us.role AS sender_role,
                us.school_id AS sender_school_id,
                ur.role AS receiver_role,
                ur.school_id AS receiver_school_id
            FROM messages m
            INNER JOIN users us ON us.id = m.sender_id
            INNER JOIN users ur ON ur.id = m.receiver_id
            WHERE (m.trash IS NULL OR m.trash = 0)
              AND COALESCE(m.type, 'msg') <> 'parent_notes'
              AND m.createdAt >= :window_start
              AND m.createdAt <= :window_end
              AND (
                  (m.sender_id IN :teacher_ids AND ur.role = 'guardian' AND ur.school_id = :school_id)
                  OR
                  (m.receiver_id IN :teacher_ids AND us.role = 'guardian' AND us.school_id = :school_id)
              )
            ORDER BY m.chat_id ASC, m.createdAt ASC, m.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "window_start": window_start,
            "window_end": window_end,
        },
    ).mappings().all()

    msgs_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    for r in msg_rows:
        sid = int(r["sender_id"])
        rid = int(r["receiver_id"])
        if sid in teacher_id_set:
            msgs_by_teacher[sid].append(r)
        elif rid in teacher_id_set:
            msgs_by_teacher[rid].append(r)

    note_rows = db.execute(
        text(
            """
            SELECT
                pn.id AS note_id,
                pn.recorded_by,
                pn.note_title,
                pn.note_content,
                pn.note_attachment,
                pn.createdAt AS created_at,
                COUNT(pns.id) AS linked_student_count
            FROM parent_notes pn
            LEFT JOIN parent_note_students pns
                ON pns.parentnote_id = pn.id
               AND (pns.trash IS NULL OR pns.trash = 0)
            WHERE pn.school_id = :school_id
              AND pn.recorded_by IN :teacher_ids
              AND (pn.trash IS NULL OR pn.trash = 0)
              AND DATE(pn.createdAt) >= :period_start
              AND DATE(pn.createdAt) <= :period_end
            GROUP BY pn.id, pn.recorded_by, pn.note_title, pn.note_content, pn.note_attachment, pn.createdAt
            ORDER BY pn.recorded_by ASC, pn.id ASC
            """
        ).bindparams(bindparam("teacher_ids", expanding=True)),
        {
            "school_id": school_id,
            "teacher_ids": teacher_ids,
            "period_start": period_start,
            "period_end": period_end,
        },
    ).mappings().all()

    notes_by_teacher: Dict[int, List[Mapping[str, Any]]] = defaultdict(list)
    for nr in note_rows:
        notes_by_teacher[int(nr["recorded_by"])].append(nr)

    return {
        tid: calculate_teacher_parent_comm_score(
            teacher_id=tid,
            chat_messages=msgs_by_teacher.get(tid, ()),
            parent_notes=notes_by_teacher.get(tid, ()),
            period_start=period_start,
            period_end=period_end,
            config=config,
        )
        for tid in teacher_ids
    }
