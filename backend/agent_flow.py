import sys
import os
import asyncio
import uuid
from typing import List, Dict, Any, TypedDict, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from backend.models.models import websocket_message, SessionEventType
from backend.services import session_event_service
from backend.services.turn_engine import TurnEngine, is_agent_config_error
from backend.services.harness_logger import get_harness_logger, preview_text, short_id

logger = get_harness_logger("openagents.orchestrator")
from langgraph.graph.state import CompiledStateGraph
from langgraph.graph import StateGraph, START, END
from langchain.agents.middleware.types import (AgentState, _InputAgentState, _OutputAgentState)
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableConfig

# --- Helper Functions ---
def _is_agent_config_error(error_str: str) -> bool:
    """Helper to determine if an error is likely a configuration or provider issue."""
    return is_agent_config_error(error_str)

async def _get_agent(agent_name: str) -> CompiledStateGraph[AgentState[Any], Any, _InputAgentState, _OutputAgentState[Any]]:
    match(agent_name):
        case "FileSystemAgent":
            from backend.agents.file_system_agent import get_agent as get_file_system_agent
            return get_file_system_agent()
        case "TerminalAgent":
            from backend.agents.terminal_agent import get_agent as get_terminal_agent
            return get_terminal_agent()
        case "ResearchAgent":
            from backend.agents.web_search_agent import get_agent as get_web_search_agent
            return get_web_search_agent()
        case "IntegratorAgent":
            from backend.agents.integrator_agent import get_agent as get_integrator_agent
            return await get_integrator_agent()
        case _:
            from backend.agents.orchestrator_agent import orchestrator
            return orchestrator
        
def _process_subtask(
    sub_task: str,
    context: List[Dict],
    compacted_state: Optional[str] = None,
) -> str:
    sections: List[str] = [sub_task]
    if compacted_state:
        sections.append(compacted_state)

    if context:
        if len(context) == 1:
            sections.append(str(context[0].get("response", "")))
        else:
            recent_lines = []
            for rec in context:
                agent = rec.get("agent_name", "Agent")
                resp = rec.get("response", "")
                recent_lines.append(f"[{agent}]: {resp}")
            sections.append("RECENT SUBTASK OUTPUTS:\n" + "\n\n".join(recent_lines))

    return "\n\n".join(part for part in sections if part)

def _evaluate_response(prompt: str, response: str):
    from backend.agents.evaluation_agent import agent as evaluation_agent
    try:
        verdict = evaluation_agent.evaluate(
            prompt=prompt,
            response=response
        )

        return True if verdict == "Proceed" else False
    except Exception as e:
        print(f"Error in evaluation_agent: {e}")
        return True

async def _invoke_agent(
    agent: CompiledStateGraph,
    prompt: str,
    context: list,
    callback=None,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    turn_engine: Optional[TurnEngine] = None,
    history: Optional[List[Dict]] = None,
):
    engine = turn_engine or TurnEngine(
        session_id=session_id,
        turn_id=turn_id,
        callback=callback,
        max_steps=3,
        evaluator=_evaluate_response,
    )
    ok, _ = await engine.run_agent_steps(
        agent=agent,
        prompt=prompt,
        context=context,
        history=history,
        start_step_index=step_index,
    )
    return ok


# --- State Definition ---
class SubTask(TypedDict):
    agent: str
    subtask: str

class OpenAgentsState(TypedDict):
    prompt: str
    base_directory: str
    history: List[Dict]
    session_id: Optional[str]
    turn_id: Optional[str]
    
    tasks: List[SubTask]
    current_task_index: int
    context: List[Dict]
    compacted_state: str
    
    error: str
    status: str

def _get_or_create_turn_engine(
    state: OpenAgentsState, config: RunnableConfig
) -> TurnEngine:
    configurable = config.get("configurable", {})
    engine = configurable.get("turn_engine")
    if isinstance(engine, TurnEngine):
        return engine
    return TurnEngine(
        session_id=state.get("session_id"),
        turn_id=state.get("turn_id"),
        callback=configurable.get("callback"),
        evaluator=_evaluate_response,
        base_directory=state.get("base_directory"),
    )


# --- Nodes ---
async def decompose_task_node(state: OpenAgentsState, config: RunnableConfig) -> Dict:
    callback = config.get("configurable", {}).get("callback")
    session_id = state.get("session_id")
    turn_id = state.get("turn_id")
    turn_engine = _get_or_create_turn_engine(state, config)
    
    prompt = state["prompt"]
    base_directory = state["base_directory"]
    history = state["history"]

    compaction = await turn_engine.compact_context(
        context=[],
        history=history,
        step_index=0,
        agent_name="OrchestratorAgent",
        existing_summary=state.get("compacted_state", ""),
    )
    retained_history = compaction.retained_history if compaction.compacted else list(history)
    compacted_state = compaction.system_state_block or state.get("compacted_state", "")
    orchestrator_history = (
        [{"role": "system", "content": compacted_state}] + retained_history
        if compacted_state
        else retained_history
    )

    snapshot = turn_engine.build_prompt_snapshot(
        step_index=0,
        agent_name="OrchestratorAgent",
        user_prompt=prompt,
        prompt_sections={
            "phase": "decompose",
            "base_directory": base_directory,
            "compacted": compaction.compacted,
        },
        history=retained_history,
    )
    await session_event_service.record_event_async(
        session_id=session_id,
        turn_id=turn_engine.turn_id if turn_id else None,
        step_index=0,
        event_type=SessionEventType.STEP_START,
        agent_name="OrchestratorAgent",
        payload={"phase": "decompose", "prompt": prompt, "prompt_snapshot": snapshot.model_dump()},
    )

    if callback:
        await callback(websocket_message(type="status", content="Decomposing task..."))
        
    logger.info(
        "[session=%s step=0] DECOMPOSE START | prompt=%s",
        short_id(session_id),
        preview_text(prompt, 100),
    )
    try:
        from backend.agents.orchestrator_agent import orchestrator
        loop = asyncio.get_running_loop()
        tasks = await loop.run_in_executor(None, orchestrator.decompose_task, prompt, base_directory, orchestrator_history)
        logger.info(
            "[session=%s step=0] DECOMPOSE END   | subtasks=%d | agents=%s",
            short_id(session_id),
            len(tasks),
            [t.get("agent") for t in tasks],
        )

        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=0,
            event_type=SessionEventType.STEP_END,
            agent_name="OrchestratorAgent",
            payload={"phase": "decompose", "status": "completed", "tasks": tasks},
        )
        
        if callback:
            await callback(websocket_message(type="tasks_decomposed", content=tasks))
            
        return {
            "tasks": tasks,
            "current_task_index": 0,
            "history": retained_history,
            "compacted_state": compacted_state,
            "error": "",
        }
    except Exception as e:
        error_str = str(e)
        print(f"DEBUG: Error in decompose_task: {error_str}")
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=0,
            event_type=SessionEventType.STEP_END,
            agent_name="OrchestratorAgent",
            payload={"phase": "decompose", "status": "failed", "error": error_str},
        )
        is_agent_error = _is_agent_config_error(error_str)
        if callback:
            await callback(websocket_message(
                type="agent_error" if is_agent_error else "error", 
                content=f"Decomposition failed: {error_str}"
            ))
        return {"error": error_str}

async def execute_subtask_node(state: OpenAgentsState, config: RunnableConfig) -> Dict:
    callback = config.get("configurable", {}).get("callback")
    session_id = state.get("session_id")
    turn_id = state.get("turn_id")
    turn_engine = _get_or_create_turn_engine(state, config)
    
    tasks = state.get("tasks", [])
    current_index = state.get("current_task_index", 0)
    context = list(state.get("context", []))
    
    if current_index >= len(tasks):
        return {}
        
    task = tasks[current_index]
    agent_name = task.get("agent")
    sub_task = task.get("subtask")
    step_index = turn_engine.next_step_index()
    
    logger.info(
        "[session=%s step=%s] SUBTASK %d/%d  | agent=%s | subtask=%s",
        short_id(session_id),
        step_index,
        current_index + 1,
        len(tasks),
        agent_name,
        preview_text(sub_task, 100),
    )
    
    # Check if agent is configured
    from backend.agents.model_providers.agent_llms import get_agent_llm
    if agent_name != "Coordinator" and not get_agent_llm(agent_name):
        error_msg = f"Agent '{agent_name}' is not configured. Please go to Settings to set it up."
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.STEP_START,
            agent_name=agent_name,
            payload={"subtask": sub_task},
        )
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "failed", "error": error_msg},
        )
        if callback:
            await callback(websocket_message(type="agent_error", content=error_msg))
        return {"error": error_msg}

    agent = await _get_agent(agent_name)
    if agent is None:
        error_msg = f"Agent '{agent_name}' failed to initialize. Please check its configuration."
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.STEP_START,
            agent_name=agent_name,
            payload={"subtask": sub_task},
        )
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.STEP_END,
            agent_name=agent_name,
            payload={"status": "failed", "error": error_msg},
        )
        if callback:
            await callback(websocket_message(type="agent_error", content=error_msg))
        return {"error": error_msg}
        
    history = list(state.get("history", []))
    compacted_state = state.get("compacted_state", "") or turn_engine.compacted_state
    compaction = await turn_engine.compact_context(
        context=context,
        history=history,
        step_index=step_index,
        agent_name=agent_name,
        existing_summary=compacted_state,
    )
    if compaction.compacted:
        context = compaction.retained_context
        history = compaction.retained_history
        compacted_state = compaction.system_state_block

    processed_sub_task = _process_subtask(sub_task, context, compacted_state=compacted_state)

    await session_event_service.record_event_async(
        session_id=session_id,
        turn_id=turn_id,
        step_index=step_index,
        event_type=SessionEventType.SUBAGENT_SPAWNED,
        agent_name=agent_name,
        payload={"subtask": sub_task},
    )

    if callback:
        await callback(websocket_message(type="agent_start", agent_name=agent_name, content=sub_task))

    if agent_name in ["FileSystemAgent", "TerminalAgent", "ResearchAgent", "IntegratorAgent"]:
        print(f"DEBUG: invoking {agent_name}")
        ok = await _invoke_agent(
            agent,
            processed_sub_task,
            context,
            callback,
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            turn_engine=turn_engine,
            history=history,
        )
        if not ok:
            error_msg = f"{agent_name} failed to do - {sub_task}"
            await session_event_service.record_event_async(
                session_id=session_id,
                turn_id=turn_id,
                step_index=step_index,
                event_type=SessionEventType.SUBAGENT_COMPLETED,
                agent_name=agent_name,
                payload={"status": "failed", "error": error_msg},
            )
            return {"error": error_msg}

        last_response = context[-1]["response"] if context else ""
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.SUBAGENT_COMPLETED,
            agent_name=agent_name,
            payload={"status": "completed", "response": last_response},
        )

    elif agent_name in ["BrowserAgent"]:
        print(f"DEBUG: invoking BrowserAgent subprocess")
        snapshot = turn_engine.build_prompt_snapshot(
            step_index=step_index,
            agent_name="BrowserAgent",
            user_prompt=processed_sub_task,
            context=context,
            history=history,
        )
        await session_event_service.record_event_async(
            session_id=session_id,
            turn_id=turn_id,
            step_index=step_index,
            event_type=SessionEventType.STEP_START,
            agent_name="BrowserAgent",
            payload={"subtask": sub_task, "prompt_snapshot": snapshot.model_dump()},
        )
        try:
            python_exe = sys.executable
            script_path = os.path.join(os.path.dirname(__file__), 'agents', 'browser_agent.py')
            
            process = await asyncio.create_subprocess_exec(
                python_exe, script_path, processed_sub_task,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            
            stdout, stderr = await process.communicate()
            res = stdout.decode().strip()
            err = stderr.decode().strip()
            
            if process.returncode == 0 and res != "Failed":
                print(f"DEBUG: BrowserAgent subprocess output: {res}")
                context.append({"id": str(uuid.uuid1()), "agent_name": "BrowserAgent", "response": res})
                await session_event_service.record_event_async(
                    session_id=session_id,
                    turn_id=turn_id,
                    step_index=step_index,
                    event_type=SessionEventType.SUBAGENT_COMPLETED,
                    agent_name="BrowserAgent",
                    payload={"status": "completed", "response": res},
                )
                await session_event_service.record_event_async(
                    session_id=session_id,
                    turn_id=turn_id,
                    step_index=step_index,
                    event_type=SessionEventType.STEP_END,
                    agent_name="BrowserAgent",
                    payload={"status": "completed"},
                )
                if callback:
                    await callback(websocket_message(type="agent_response", agent_name="BrowserAgent", content=res))
            else:
                error_msg = f"BrowserAgent failed: {err if err else res}"
                print(f"DEBUG: {error_msg}")
                await session_event_service.record_event_async(
                    session_id=session_id,
                    turn_id=turn_id,
                    step_index=step_index,
                    event_type=SessionEventType.SUBAGENT_COMPLETED,
                    agent_name="BrowserAgent",
                    payload={"status": "failed", "error": error_msg},
                )
                await session_event_service.record_event_async(
                    session_id=session_id,
                    turn_id=turn_id,
                    step_index=step_index,
                    event_type=SessionEventType.STEP_END,
                    agent_name="BrowserAgent",
                    payload={"status": "failed", "error": error_msg},
                )
                if callback:
                    await callback(websocket_message(type="agent_error", content=error_msg))
                return {"error": error_msg}
        except Exception as e:
            error_msg = f"Error launching BrowserAgent subprocess: {e}"
            print(f"DEBUG: {error_msg}")
            await session_event_service.record_event_async(
                session_id=session_id,
                turn_id=turn_id,
                step_index=step_index,
                event_type=SessionEventType.SUBAGENT_COMPLETED,
                agent_name="BrowserAgent",
                payload={"status": "failed", "error": error_msg},
            )
            await session_event_service.record_event_async(
                session_id=session_id,
                turn_id=turn_id,
                step_index=step_index,
                event_type=SessionEventType.STEP_END,
                agent_name="BrowserAgent",
                payload={"status": "failed", "error": error_msg},
            )
            if callback:
                await callback(websocket_message(type="agent_error", content=error_msg))
            return {"error": error_msg}

    return {
        "context": context,
        "history": history,
        "compacted_state": turn_engine.compacted_state or compacted_state,
        "current_task_index": current_index + 1,
    }

def router_node(state: OpenAgentsState):
    if state.get("error"):
        return END
    
    tasks = state.get("tasks", [])
    current_index = state.get("current_task_index", 0)
    
    if current_index < len(tasks):
        return "execute_subtask_node"
    
    return END

async def final_node(state: OpenAgentsState, config: RunnableConfig):
    callback = config.get("configurable", {}).get("callback")
    if not state.get("error"):
        if callback:
            await callback(websocket_message(type="complete", content="All tasks completed successfully."))
    return {}

# --- Graph Compilation ---
workflow = StateGraph(OpenAgentsState)

workflow.add_node("decompose_task_node", decompose_task_node)
workflow.add_node("execute_subtask_node", execute_subtask_node)
workflow.add_node("final_node", final_node)

workflow.add_edge(START, "decompose_task_node")
workflow.add_conditional_edges(
    "decompose_task_node",
    router_node,
    {
        "execute_subtask_node": "execute_subtask_node",
        END: END
    }
)
workflow.add_conditional_edges(
    "execute_subtask_node",
    router_node,
    {
        "execute_subtask_node": "execute_subtask_node",
        END: "final_node"
    }
)
workflow.add_edge("final_node", END)

multi_agent_graph = workflow.compile()

async def execute(
    prompt,
    base_directory,
    history: List[Dict] = [],
    callback=None,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
):
    manage_turn = bool(session_id and not turn_id)
    turn_engine = TurnEngine(
        session_id=session_id,
        turn_id=turn_id,
        callback=callback,
        evaluator=_evaluate_response,
        base_directory=base_directory,
    )
    if manage_turn:
        await turn_engine.start_turn(
            prompt=prompt,
            metadata={"base_directory": base_directory, "chat_mode": "multiagent"},
        )

    initial_state = {
        "prompt": prompt,
        "base_directory": base_directory,
        "history": history,
        "session_id": session_id,
        "turn_id": turn_engine.turn_id,
        "tasks": [],
        "current_task_index": 0,
        "context": [],
        "compacted_state": "",
        "error": "",
        "status": ""
    }
    config = {"configurable": {"callback": callback, "turn_engine": turn_engine}}

    turn_status = "completed"
    turn_error: Optional[str] = None
    try:
        result_state = await multi_agent_graph.ainvoke(initial_state, config=config)
        if isinstance(result_state, dict) and result_state.get("error"):
            turn_status = "failed"
            turn_error = result_state["error"]
    except asyncio.CancelledError:
        turn_status = "cancelled"
        turn_error = "Execution cancelled."
        raise
    except Exception as exc:
        turn_status = "failed"
        turn_error = str(exc)
        raise
    finally:
        if manage_turn:
            await turn_engine.end_turn(status=turn_status, error=turn_error)

async def main():
    await execute("Web Search about AI and save the results to `results.md`.", base_directory=".")

if __name__ == "__main__":
    asyncio.run(main())