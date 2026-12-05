import os
import sys

# Add project root to path to support both backend.main and main imports
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from backend.db.database import engine, Base, get_db, SessionLocal
from backend.models.models import (
    Conversation,
    AgentConfig,
    SessionEvent,
    SessionEventType,
    agent_config_create,
    agent_config_response,
    websocket_message,
    UserRequest,
)
from backend.services.websocket_manager import manager
from backend.services import conversation_service
from backend.services import session_event_service
from backend.services.tool_guard import tool_guard_manager
from backend.services.interaction_manager import interaction_manager
from backend.chat_flow import handle_general_chat
from backend.agent_flow import execute
from backend.routers.agent_config import router as config_router, init_db
from backend.routers.auth import router as auth_router
from backend.routers.conversations import router as conversations_router
from backend.routers.custom_agents import router as custom_agents_router
from backend.routers.mcp_servers import router as mcp_servers_router
from backend.routers.oauth import router as oauth_router
from backend.routers.session_events import router as session_events_router

import json
import asyncio
import uuid
import datetime
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Dict, Any

# Create database tables
Base.metadata.create_all(bind=engine)

def check_and_migrate_db():
    from sqlalchemy import text
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)")).fetchall()]
            if "status" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN status VARCHAR DEFAULT 'offline'"))
            if "status_message" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN status_message VARCHAR DEFAULT NULL"))
            if "tools" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN tools JSON DEFAULT '[]'"))
            conn.commit()
    except Exception as e:
        print(f"[DB Migration] Check skipped or failed: {e}")

check_and_migrate_db()

# Initialize database with default configs
init_db()

from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="OpenAgents Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins for development
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(config_router, tags=["config"])
app.include_router(auth_router, tags=["auth"])
app.include_router(conversations_router)
app.include_router(custom_agents_router, tags=["custom_agents"])
app.include_router(mcp_servers_router, tags=["mcp_servers"])
app.include_router(oauth_router, tags=["oauth"])
app.include_router(session_events_router)

active_tasks: Dict[str, asyncio.Task] = {}

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg_data = json.loads(data)
                if msg_data.get("action") == "cancel":
                    session_id = msg_data.get("session_id")
                    tool_guard_manager.cancel_session_approvals(session_id)
                    interaction_manager.cancel_session_questions(session_id)
                    if session_id in active_tasks:
                        active_tasks[session_id].cancel()
                        await manager.send_json_safe(websocket_message(type="status", content="Execution cancelled by user.", session_id=session_id), websocket)
                    continue

                if msg_data.get("action") == "answer_question":
                    question_id = msg_data.get("question_id")
                    raw_answers = msg_data.get("answers") or []
                    custom_text = msg_data.get("custom_text")
                    if question_id:
                        interaction_manager.resolve_question(
                            question_id,
                            answers=raw_answers if isinstance(raw_answers, list) else [str(raw_answers)],
                            custom_text=custom_text,
                        )
                    continue

                if msg_data.get("action") == "tool_approval":
                    approval_id = msg_data.get("approval_id")
                    approved = bool(msg_data.get("approved", False))
                    reason = msg_data.get("reason")
                    remember_for_session = bool(msg_data.get("remember_for_session", False))
                    if approval_id:
                        tool_guard_manager.resolve_approval(
                            approval_id,
                            approved=approved,
                            reason=reason,
                            remember_for_session=remember_for_session,
                        )
                    continue

                if msg_data.get("action") == "replay":
                    session_id = msg_data.get("session_id")
                    after_seq = int(msg_data.get("after_seq", 0) or 0)
                    if session_id:
                        replay_db = SessionLocal()
                        try:
                            events = session_event_service.get_events(
                                replay_db,
                                session_id=session_id,
                                after_seq=after_seq,
                            )
                            for ev in events:
                                await manager.send_json_safe(
                                    websocket_message(
                                        type="session_event",
                                        session_id=session_id,
                                        agent_name=ev.agent_name,
                                        step=ev.step_index,
                                        content={
                                            "event_id": ev.event_id,
                                            "turn_id": ev.turn_id,
                                            "seq": ev.seq,
                                            "event_type": ev.event_type,
                                            "payload": ev.payload,
                                            "created_at": ev.created_at.isoformat() if ev.created_at else None,
                                        },
                                    ),
                                    websocket,
                                )
                        finally:
                            replay_db.close()
                    continue

                try:
                    request = UserRequest.model_validate(msg_data)
                except Exception as e:
                     await manager.send_json_safe(websocket_message(type="error", content=f"Invalid request format: {str(e)}"), websocket)
                     continue

                prompt = request.prompt
                session_id = request.session_id
                # History is available in request.history if needed for context
                history = request.history or []
                base_directory = request.base_directory
                chat_mode = getattr(request, 'chat_mode', 'multiagent')
                turn_id = str(uuid.uuid4())

                # Persist user prompt to conversation storage and append turn/start event
                db_session = SessionLocal()
                try:
                    conversation_service.append_message_to_conversation(
                        db_session,
                        convo_id=session_id,
                        message={
                            "id": str(uuid.uuid4())[:8],
                            "role": "user",
                            "content": prompt,
                            "timestamp": int(datetime.datetime.now().timestamp() * 1000)
                        },
                        auto_title=True
                    )
                    session_event_service.append_event(
                        db_session,
                        session_id=session_id,
                        turn_id=turn_id,
                        event_type=SessionEventType.TURN_START,
                        payload={
                            "prompt": prompt,
                            "base_directory": base_directory,
                            "chat_mode": chat_mode,
                        },
                    )
                except Exception as e:
                    print(f"Error persisting user message / turn start: {e}")
                finally:
                    db_session.close()

                async def streaming_callback(event: websocket_message):
                    event.session_id = session_id
                    await manager.send_json_safe(event, websocket)

                    # Persist assistant responses and tool outputs
                    if event.type in ("agent_response", "tool_output", "error"):
                        callback_db = SessionLocal()
                        try:
                            conversation_service.append_message_to_conversation(
                                callback_db,
                                convo_id=session_id,
                                message={
                                    "id": str(uuid.uuid4())[:8],
                                    "role": "assistant",
                                    "content": event.content,
                                    "type": event.type,
                                    "agentName": event.agent_name,
                                    "timestamp": int(datetime.datetime.now().timestamp() * 1000)
                                },
                                auto_title=False
                            )
                        except Exception as err:
                            print(f"Error persisting assistant message: {err}")
                        finally:
                            callback_db.close()

                async def run_task():
                    turn_status = "completed"
                    turn_error = None
                    try:
                        if chat_mode == "chat":
                            await handle_general_chat(
                                prompt,
                                history,
                                streaming_callback,
                                session_id=session_id,
                                turn_id=turn_id,
                            )
                        else:
                            await execute(
                                prompt,
                                base_directory=base_directory,
                                history=history,
                                callback=streaming_callback,
                                session_id=session_id,
                                turn_id=turn_id,
                            )
                    except asyncio.CancelledError:
                        turn_status = "cancelled"
                        turn_error = "Execution cancelled by user."
                        print(f"Task for session {session_id} was cancelled")
                        await streaming_callback(websocket_message(type="error", content="Task execution stopped.", session_id=session_id))
                    except Exception as exc:
                        turn_status = "failed"
                        turn_error = str(exc)
                        await streaming_callback(websocket_message(type="error", content=turn_error, session_id=session_id))
                    finally:
                        tool_guard_manager.cancel_session_approvals(session_id)
                        interaction_manager.cancel_session_questions(session_id)
                        interaction_manager.clear_turn_answers(turn_id)
                        await session_event_service.record_event_async(
                            session_id=session_id,
                            turn_id=turn_id,
                            event_type=SessionEventType.TURN_END,
                            payload={
                                "status": turn_status,
                                "error": turn_error,
                            },
                        )
                        if session_id in active_tasks:
                            del active_tasks[session_id]

                task = asyncio.create_task(run_task())
                active_tasks[session_id] = task


            except json.JSONDecodeError:
                await manager.send_json_safe(websocket_message(type="error", content="Invalid JSON format"), websocket)
            except WebSocketDisconnect:
                raise
            except Exception as e:
                await manager.send_json_safe(websocket_message(type="error", content=str(e)), websocket)

    except WebSocketDisconnect:
        manager.disconnect(websocket)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
