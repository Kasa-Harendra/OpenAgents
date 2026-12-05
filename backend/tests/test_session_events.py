import os
import tempfile
import unittest.mock as mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Configure an isolated temporary DB before importing backend modules
_TMP_DIR = tempfile.mkdtemp(prefix="openagents_test_")
os.environ["OPENAGENTS_DIR"] = _TMP_DIR
os.environ["OPENAGENTS_DB_PATH"] = os.path.join(_TMP_DIR, "test_openagents.db")

from backend.db.database import Base, SessionLocal, engine, get_db  # noqa: E402
from backend.models.models import SessionEvent, SessionEventType  # noqa: E402
from backend.routers.session_events import router as session_events_router  # noqa: E402
from backend.services import session_event_service  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(session_events_router)

    def override_get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


def test_append_events_monotonic_seq_and_session_isolation(db):
    e1 = session_event_service.append_event(
        db, session_id="s1", turn_id="t1", event_type=SessionEventType.TURN_START, payload={"prompt": "hello"}
    )
    e2 = session_event_service.append_event(
        db, session_id="s1", turn_id="t1", step_index=1, event_type=SessionEventType.STEP_START, agent_name="FileSystemAgent"
    )
    e_other = session_event_service.append_event(
        db, session_id="s2", turn_id="t2", event_type=SessionEventType.TURN_START, payload={"prompt": "other"}
    )

    assert e1.seq == 1
    assert e2.seq == 2
    assert e_other.seq == 1
    assert session_event_service.get_latest_seq(db, "s1") == 2
    assert session_event_service.get_latest_seq(db, "s2") == 1


def test_session_event_immutability(db):
    ev = session_event_service.append_event(
        db, session_id="s-imm", turn_id="t1", event_type=SessionEventType.TURN_START, payload={"prompt": "immutable"}
    )

    ev.payload = {"prompt": "tampered"}
    with pytest.raises(ValueError, match="immutable"):
        db.commit()
    db.rollback()

    persisted = db.query(SessionEvent).filter(SessionEvent.event_id == ev.event_id).one()
    with pytest.raises(ValueError, match="immutable"):
        db.delete(persisted)
        db.commit()
    db.rollback()


def test_all_dsh_event_types_supported(db):
    all_types = [
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.THOUGHT_CHUNK,
        SessionEventType.MESSAGE_CHUNK,
        SessionEventType.TOOL_ADMISSION_REQUESTED,
        SessionEventType.TOOL_APPROVED,
        SessionEventType.TOOL_REJECTED,
        SessionEventType.TOOL_EXECUTION_START,
        SessionEventType.TOOL_EXECUTION_END,
        SessionEventType.TOOL_SPILLED,
        SessionEventType.USER_QUESTION_ASKED,
        SessionEventType.USER_QUESTION_ANSWERED,
        SessionEventType.SUBAGENT_SPAWNED,
        SessionEventType.SUBAGENT_COMPLETED,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    for idx, etype in enumerate(all_types, start=1):
        ev = session_event_service.append_event(
            db, session_id="s-all", turn_id="t-all", step_index=1, event_type=etype, payload={"idx": idx}
        )
        assert ev.seq == idx
        assert ev.event_type == etype.value

    with pytest.raises(ValueError, match="Unsupported SessionEventType"):
        session_event_service.append_event(db, session_id="s-all", event_type="invalid/type")


def test_cursor_replay_and_filters(db):
    for i, etype in enumerate(
        [
            SessionEventType.TURN_START,
            SessionEventType.STEP_START,
            SessionEventType.MESSAGE_CHUNK,
            SessionEventType.STEP_END,
            SessionEventType.TURN_END,
        ],
        start=1,
    ):
        session_event_service.append_event(
            db,
            session_id="s-replay",
            turn_id="t1" if i <= 3 else "t2",
            event_type=etype,
            payload={"i": i},
        )

    after_2 = session_event_service.get_events(db, session_id="s-replay", after_seq=2)
    assert [e.seq for e in after_2] == [3, 4, 5]

    only_t1 = session_event_service.get_events(db, session_id="s-replay", turn_id="t1")
    assert [e.seq for e in only_t1] == [1, 2, 3]

    only_chunks = session_event_service.get_events(
        db, session_id="s-replay", event_types=[SessionEventType.MESSAGE_CHUNK.value]
    )
    assert len(only_chunks) == 1
    assert only_chunks[0].seq == 3


def test_reconstruct_session_state_completed_and_crashed(db):
    # Turn 1 completes cleanly with subagent + tool + question
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", event_type=SessionEventType.TURN_START, payload={"prompt": "Build app", "chat_mode": "multiagent"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.STEP_START, agent_name="FileSystemAgent", payload={"subtask": "Create file"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.SUBAGENT_SPAWNED, agent_name="FileSystemAgent", payload={"subtask": "Create file"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.TOOL_EXECUTION_START, agent_name="FileSystemAgent", payload={"tool_name": "write_file"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.TOOL_EXECUTION_END, agent_name="FileSystemAgent", payload={"tool_name": "write_file", "status": "completed"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.MESSAGE_CHUNK, agent_name="FileSystemAgent", payload={"chunk": "Created "}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.MESSAGE_CHUNK, agent_name="FileSystemAgent", payload={"chunk": "main.py"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.SUBAGENT_COMPLETED, agent_name="FileSystemAgent", payload={"status": "completed", "response": "Created main.py"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", step_index=1, event_type=SessionEventType.STEP_END, agent_name="FileSystemAgent", payload={"status": "completed"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t1", event_type=SessionEventType.TURN_END, payload={"status": "completed"}
    )

    state_ok = session_event_service.reconstruct_session_state(db, "s-rec")
    assert state_ok["last_seq"] == 10
    assert state_ok["is_crashed_or_incomplete"] is False
    assert state_ok["active_turn_id"] is None
    assert len(state_ok["turns"]) == 1
    assert state_ok["turns"][0]["response"] == "Created main.py"
    assert state_ok["turns"][0]["status"] == "completed"
    assert len(state_ok["context"]) == 1
    assert state_ok["context"][0]["agent_name"] == "FileSystemAgent"

    # Turn 2 starts and crashes mid-flight (no turn/end)
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t2", event_type=SessionEventType.TURN_START, payload={"prompt": "Run tests", "chat_mode": "multiagent"}
    )
    session_event_service.append_event(
        db, session_id="s-rec", turn_id="t2", step_index=1, event_type=SessionEventType.USER_QUESTION_ASKED, payload={"question_id": "q1", "question": "Which env?"}
    )

    state_crashed = session_event_service.reconstruct_session_state(db, "s-rec")
    assert state_crashed["last_seq"] == 12
    assert state_crashed["is_crashed_or_incomplete"] is True
    assert state_crashed["active_turn_id"] == "t2"
    assert state_crashed["turns"][1]["status"] == "running"
    assert state_crashed["turns"][1]["questions"][0]["status"] == "pending"


def test_session_events_api_endpoints(client, db):
    session_event_service.append_event(
        db, session_id="api-s1", turn_id="t1", event_type=SessionEventType.TURN_START, payload={"prompt": "hi"}
    )
    session_event_service.append_event(
        db, session_id="api-s1", turn_id="t1", step_index=1, event_type=SessionEventType.MESSAGE_CHUNK, agent_name="Coordinator (Chat)", payload={"chunk": "hello!"}
    )
    session_event_service.append_event(
        db, session_id="api-s1", turn_id="t1", event_type=SessionEventType.TURN_END, payload={"status": "completed"}
    )

    resp = client.get("/api/sessions/api-s1/events?after_seq=1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["session_id"] == "api-s1"
    assert data["after_seq"] == 1
    assert data["latest_seq"] == 3
    assert len(data["events"]) == 2
    assert [e["seq"] for e in data["events"]] == [2, 3]

    state_resp = client.get("/api/sessions/api-s1/state")
    assert state_resp.status_code == 200
    state_data = state_resp.json()
    assert state_data["last_seq"] == 3
    assert state_data["is_crashed_or_incomplete"] is False
    assert state_data["turns"][0]["response"] == "hello!"
