import sys
import os
from typing import List, Dict, Any, TypedDict, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from backend.models.models import websocket_message, SessionEventType
from backend.services import session_event_service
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

    await session_event_service.record_event_async(
        session_id=session_id,
        turn_id=turn_id,
        step_index=1,
        event_type=SessionEventType.STEP_START,
        agent_name=agent_name,
        payload={"prompt": state["prompt"]},
    )
    
    model = get_agent_llm('Coordinator')
    if not model:
        error_msg = "Coordinator LLM not configured for chat."
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=1,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "failed", "error": error_msg},
        )
        if callback:
            await callback(websocket_message(type="error", content=error_msg))
        return {"error": error_msg}
        
    system_prompt_str = get_agent_system_prompt("ChatMode", "You are helpful assistant")
    messages = [SystemMessage(content=system_prompt_str)]
    
    for msg in state.get("history", []):
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "agent":
            messages.append(AIMessage(content=content))
            
    messages.append(HumanMessage(content=state["prompt"]))
    
    try:
        response_content = ""
        async for chunk in model.astream(messages):
            if chunk.content:
                response_content += chunk.content
                await session_event_service.record_event_async(
                    session_id=session_id,
                    turn_id=turn_id,
                    step_index=1,
                    event_type=SessionEventType.MESSAGE_CHUNK,
                    agent_name=agent_name,
                    payload={"chunk": chunk.content},
                )
                if callback:
                    await callback(websocket_message(
                        type="content_chunk",
                        agent_name=agent_name,
                        chunk=chunk.content
                    ))
        
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=1,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "completed", "response": response_content},
        )
        if callback:
            await callback(websocket_message(
                type="agent_response",
                agent_name=agent_name,
                content=response_content
            ))
            await callback(websocket_message(type="complete", content="Chat completed."))
            
        return {"response": response_content, "error": ""}
        
    except Exception as e:
        error_msg = f"Chat error: {str(e)}"
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=1,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "failed", "error": error_msg},
        )
        if callback:
            await callback(websocket_message(type="error", content=error_msg))
        return {"error": error_msg}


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
    initial_state = {
        "prompt": prompt,
        "history": history,
        "session_id": session_id,
        "turn_id": turn_id,
        "messages": [],
        "response": "",
        "error": ""
    }
    config = {"configurable": {"callback": callback}}
    
    await chat_graph.ainvoke(initial_state, config=config)
