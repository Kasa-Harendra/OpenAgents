import sys
import os
import asyncio
from typing import List, Dict, Any, TypedDict, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from backend.models.models import websocket_message, SessionEventType
from backend.services import session_event_service
from backend.services.turn_engine import TurnEngine
from backend.agents.model_providers.agent_llms import get_agent_llm
from backend.agents.prompts.prompts import get_agent_system_prompt
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage, BaseMessage
from langgraph.graph import StateGraph, START, END
from langchain_core.runnables import RunnableConfig

class ChatState(TypedDict):
    prompt: str
    history: List[Dict[str, Any]]
    session_id: Optional[str]
    turn_id: Optional[str]
    messages: List[BaseMessage]
    response: str
    error: str

async def chat_node(state: ChatState, config: RunnableConfig) -> Dict:
    callback = config.get("configurable", {}).get("callback")
    session_id = state.get("session_id")
    turn_id = state.get("turn_id")
    agent_name = "Coordinator (Chat)"
    turn_engine = config.get("configurable", {}).get("turn_engine") or TurnEngine(
        session_id=session_id,
        turn_id=turn_id,
        callback=callback,
    )

    model = get_agent_llm('Coordinator')
    if not model:
        error_msg = "Coordinator LLM not configured for chat."
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_engine.turn_id,
            step_index=1,
            event_type=SessionEventType.STEP_START,
            agent_name=agent_name,
            payload={"prompt": state["prompt"]},
        )
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_engine.turn_id,
            step_index=1,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "failed", "error": error_msg},
        )
        if callback:
            await callback(websocket_message(type="error", content=error_msg))
        return {"error": error_msg}

    raw_history = state.get("history", [])
    compaction = await turn_engine.compact_context(
        context=[],
        history=raw_history,
        step_index=1,
        agent_name=agent_name,
    )
    effective_history = compaction.retained_history if compaction.compacted else raw_history

    system_prompt_str = get_agent_system_prompt("ChatMode", "You are helpful assistant")
    messages: List[BaseMessage] = [SystemMessage(content=system_prompt_str)]
    if compaction.compacted and compaction.system_state_block:
        messages.append(SystemMessage(content=compaction.system_state_block))

    for msg in effective_history:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role in ("agent", "assistant"):
            messages.append(AIMessage(content=content))

    messages.append(HumanMessage(content=state["prompt"]))

    step_result = await turn_engine.run_chat_step(
        model=model,
        messages=messages,
        user_prompt=state["prompt"],
        agent_name=agent_name,
        step_index=1,
        system_prompt=system_prompt_str,
        history=effective_history,
    )
    if step_result.status == "completed":
        return {"response": step_result.response, "error": ""}
    return {"error": step_result.error or "Chat step failed."}


# --- Graph Compilation ---
workflow = StateGraph(ChatState)
workflow.add_node("chat_node", chat_node)
workflow.add_edge(START, "chat_node")
workflow.add_edge("chat_node", END)

chat_graph = workflow.compile()

async def handle_general_chat(
    prompt: str,
    history: List[Dict[str, Any]],
    callback,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
):
    manage_turn = bool(session_id and not turn_id)
    turn_engine = TurnEngine(
        session_id=session_id,
        turn_id=turn_id,
        callback=callback,
    )
    if manage_turn:
        await turn_engine.start_turn(prompt=prompt, metadata={"chat_mode": "chat"})

    initial_state = {
        "prompt": prompt,
        "history": history,
        "session_id": session_id,
        "turn_id": turn_engine.turn_id,
        "messages": [],
        "response": "",
        "error": ""
    }
    config = {"configurable": {"callback": callback, "turn_engine": turn_engine}}

    turn_status = "completed"
    turn_error: Optional[str] = None
    try:
        result_state = await chat_graph.ainvoke(initial_state, config=config)
        if isinstance(result_state, dict) and result_state.get("error"):
            turn_status = "failed"
            turn_error = result_state["error"]
    except asyncio.CancelledError:
        turn_status = "cancelled"
        turn_error = "Chat cancelled."
        raise
    except Exception as exc:
        turn_status = "failed"
        turn_error = str(exc)
        raise
    finally:
        if manage_turn:
            await turn_engine.end_turn(status=turn_status, error=turn_error)
