import asyncio
import datetime
import uuid
from typing import Any, Dict, List, Optional, Union

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.db.database import SessionLocal
from backend.models.models import SessionEvent, SessionEventType

VALID_EVENT_TYPES = {e.value for e in SessionEventType}


def _normalize_event_type(event_type: Union[SessionEventType, str]) -> str:
    value = event_type.value if isinstance(event_type, SessionEventType) else str(event_type)
    if value not in VALID_EVENT_TYPES:
        raise ValueError(f"Unsupported SessionEventType: {value}")
    return value


def get_latest_seq(db: Session, session_id: str) -> int:
    """Return the highest sequence number for a session, or 0 if no events exist."""
    latest = (
        db.query(func.max(SessionEvent.seq))
        .filter(SessionEvent.session_id == session_id)
        .scalar()
    )
    return int(latest or 0)


def append_event(
    db: Session,
    session_id: str,
    event_type: Union[SessionEventType, str],
    payload: Optional[Dict[str, Any]] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: Optional[str] = None,
    event_id: Optional[str] = None,
) -> SessionEvent:
    """Append an immutable SessionEvent with a strictly monotonic per-session seq."""
    normalized_type = _normalize_event_type(event_type)
    safe_payload = dict(payload) if payload is not None else {}

    max_attempts = 5
    for attempt in range(max_attempts):
        next_seq = get_latest_seq(db, session_id) + 1
        record = SessionEvent(
            event_id=event_id or str(uuid.uuid4()),
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            seq=next_seq,
            event_type=normalized_type,
            agent_name=agent_name,
            payload=safe_payload,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        db.add(record)
        try:
            db.commit()
            db.refresh(record)
            return record
        except IntegrityError:
            db.rollback()
            if attempt == max_attempts - 1:
                raise

    raise RuntimeError("Failed to append SessionEvent after retries.")


def record_event(
    session_id: str,
    event_type: Union[SessionEventType, str],
    payload: Optional[Dict[str, Any]] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: Optional[str] = None,
) -> Optional[SessionEvent]:
    """Convenience helper that opens a short-lived DB session to append an event."""
    if not session_id:
        return None
    db = SessionLocal()
    try:
        return append_event(
            db=db,
            session_id=session_id,
            event_type=event_type,
            payload=payload,
            turn_id=turn_id,
            step_index=step_index,
            agent_name=agent_name,
        )
    except Exception as err:
        print(f"[SessionEvent] Failed to record {event_type} for session {session_id}: {err}")
        return None
    finally:
        db.close()


async def record_event_async(
    session_id: str,
    event_type: Union[SessionEventType, str],
    payload: Optional[Dict[str, Any]] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: Optional[str] = None,
) -> Optional[SessionEvent]:
    """Async wrapper around record_event using a worker thread."""
    if not session_id:
        return None
    return await asyncio.to_thread(
        record_event,
        session_id,
        event_type,
        payload,
        turn_id,
        step_index,
        agent_name,
    )


def get_events(
    db: Session,
    session_id: str,
    after_seq: int = 0,
    turn_id: Optional[str] = None,
    event_types: Optional[List[str]] = None,
    limit: int = 500,
) -> List[SessionEvent]:
    """Fetch ordered SessionEvents for replay, audit, or cursor-based resume."""
    query = db.query(SessionEvent).filter(
        SessionEvent.session_id == session_id,
        SessionEvent.seq > after_seq,
    )
    if turn_id is not None:
        query = query.filter(SessionEvent.turn_id == turn_id)
    if event_types:
        query = query.filter(SessionEvent.event_type.in_(event_types))

    return (
        query.order_by(SessionEvent.seq.asc())
        .limit(max(1, min(limit, 5000)))
        .all()
    )


def reconstruct_session_state(db: Session, session_id: str) -> Dict[str, Any]:
    """Replay the SessionEvent log to reconstruct turn state, context, and crash status."""
    events = (
        db.query(SessionEvent)
        .filter(SessionEvent.session_id == session_id)
        .order_by(SessionEvent.seq.asc())
        .all()
    )

    turns_by_id: Dict[str, Dict[str, Any]] = {}
    turn_order: List[str] = []
    context: List[Dict[str, Any]] = []
    active_turn_id: Optional[str] = None
    last_seq = 0

    def _ensure_turn(t_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not t_id:
            return None
        if t_id not in turns_by_id:
            turns_by_id[t_id] = {
                "turn_id": t_id,
                "prompt": None,
                "chat_mode": None,
                "status": "running",
                "steps": [],
                "tool_calls": [],
                "subagents": [],
                "questions": [],
                "response": "",
                "error": None,
                "start_seq": None,
                "end_seq": None,
            }
            turn_order.append(t_id)
        return turns_by_id[t_id]

    for ev in events:
        last_seq = ev.seq
        payload = ev.payload or {}
        etype = ev.event_type
        turn = _ensure_turn(ev.turn_id)

        if etype == SessionEventType.TURN_START.value:
            if turn is not None:
                turn["prompt"] = payload.get("prompt")
                turn["chat_mode"] = payload.get("chat_mode")
                turn["status"] = "running"
                turn["start_seq"] = ev.seq
            active_turn_id = ev.turn_id

        elif etype == SessionEventType.TURN_END.value:
            if turn is not None:
                turn["status"] = payload.get("status", "completed")
                turn["error"] = payload.get("error")
                if payload.get("response") and not turn["response"]:
                    turn["response"] = payload["response"]
                turn["end_seq"] = ev.seq
            if active_turn_id == ev.turn_id:
                active_turn_id = None

        elif etype == SessionEventType.STEP_START.value and turn is not None:
            turn["steps"].append({
                "step_index": ev.step_index,
                "agent_name": ev.agent_name,
                "subtask": payload.get("subtask"),
                "status": "running",
                "seq": ev.seq,
            })

        elif etype == SessionEventType.STEP_END.value and turn is not None:
            matched = False
            for step in reversed(turn["steps"]):
                if step.get("step_index") == ev.step_index and step.get("status") == "running":
                    step["status"] = payload.get("status", "completed")
                    step["error"] = payload.get("error")
                    matched = True
                    break
            if not matched:
                turn["steps"].append({
                    "step_index": ev.step_index,
                    "agent_name": ev.agent_name,
                    "status": payload.get("status", "completed"),
                    "error": payload.get("error"),
                    "seq": ev.seq,
                })

        elif etype == SessionEventType.MESSAGE_CHUNK.value and turn is not None:
            chunk = payload.get("chunk", "")
            if chunk:
                turn["response"] += chunk

        elif etype in (
            SessionEventType.TOOL_ADMISSION_REQUESTED.value,
            SessionEventType.TOOL_APPROVED.value,
            SessionEventType.TOOL_REJECTED.value,
            SessionEventType.TOOL_EXECUTION_START.value,
            SessionEventType.TOOL_EXECUTION_END.value,
            SessionEventType.TOOL_SPILLED.value,
        ) and turn is not None:
            turn["tool_calls"].append({
                "seq": ev.seq,
                "event_type": etype,
                "agent_name": ev.agent_name,
                "tool_name": payload.get("tool_name"),
                "details": payload,
            })

        elif etype == SessionEventType.USER_QUESTION_ASKED.value and turn is not None:
            turn["questions"].append({
                "question_id": payload.get("question_id"),
                "question": payload.get("question"),
                "status": "pending",
                "answer": None,
            })

        elif etype == SessionEventType.USER_QUESTION_ANSWERED.value and turn is not None:
            q_id = payload.get("question_id")
            for q in reversed(turn["questions"]):
                if q.get("question_id") == q_id:
                    q["status"] = "answered"
                    q["answer"] = payload.get("answer")
                    break

        elif etype == SessionEventType.SUBAGENT_SPAWNED.value and turn is not None:
            turn["subagents"].append({
                "agent_name": ev.agent_name,
                "subtask": payload.get("subtask"),
                "status": "running",
                "seq": ev.seq,
            })

        elif etype == SessionEventType.SUBAGENT_COMPLETED.value:
            response_text = payload.get("response", "")
            status = payload.get("status", "completed")
            if turn is not None:
                for sub in reversed(turn["subagents"]):
                    if sub.get("agent_name") == ev.agent_name and sub.get("status") == "running":
                        sub["status"] = status
                        sub["response"] = response_text
                        sub["error"] = payload.get("error")
                        break
            if status == "completed" and response_text:
                context.append({
                    "id": ev.event_id,
                    "agent_name": ev.agent_name,
                    "response": response_text,
                })

        elif etype == SessionEventType.CONTEXT_COMPACTED.value and turn is not None:
            turn.setdefault("compactions", []).append({
                "seq": ev.seq,
                "step_index": ev.step_index,
                "agent_name": ev.agent_name,
                "compacted_subtask_count": payload.get("compacted_subtask_count", 0),
                "pruned_history_count": payload.get("pruned_history_count", 0),
                "pruned_tool_payloads": payload.get("pruned_tool_payloads", 0),
                "chars_saved": payload.get("chars_saved", 0),
            })

    ordered_turns = [turns_by_id[t_id] for t_id in turn_order]
    return {
        "session_id": session_id,
        "last_seq": last_seq,
        "active_turn_id": active_turn_id,
        "is_crashed_or_incomplete": active_turn_id is not None,
        "turns": ordered_turns,
        "context": context,
    }
