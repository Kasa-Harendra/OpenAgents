from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.database import get_db
from backend.models.models import (
    SessionEventReplayResponse,
    SessionEventResponse,
    SessionResumeState,
)
from backend.services import session_event_service

router = APIRouter(prefix="/api/sessions", tags=["session_events"])


@router.get("/{session_id}/events", response_model=SessionEventReplayResponse)
def get_session_events(
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
    turn_id: Optional[str] = Query(default=None),
    event_type: Optional[List[str]] = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """Retrieve ordered, immutable SessionEvents for replay, audit, or cursor-based resume."""
    events = session_event_service.get_events(
        db=db,
        session_id=session_id,
        after_seq=after_seq,
        turn_id=turn_id,
        event_types=event_type,
        limit=limit,
    )
    latest_seq = session_event_service.get_latest_seq(db, session_id)
    return SessionEventReplayResponse(
        session_id=session_id,
        after_seq=after_seq,
        latest_seq=latest_seq,
        events=[SessionEventResponse.model_validate(e) for e in events],
    )


@router.get("/{session_id}/state", response_model=SessionResumeState)
def get_session_state(
    session_id: str,
    db: Session = Depends(get_db),
):
    """Reconstruct session execution state from the append-only SessionEvent log."""
    state = session_event_service.reconstruct_session_state(db, session_id)
    return SessionResumeState(**state)
