import asyncio
import datetime
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from pydantic import BaseModel, Field

from backend.models.models import SessionEventType, websocket_message
from backend.services import session_event_service
from backend.services.context_compactor import (
    CompactionResult,
    ContextCompactor,
    create_configured_compactor,
)
from backend.services.output_spiller import (
    DEFAULT_SPILL_THRESHOLD,
    SpillRecord,
    get_spill_context,
    reset_spill_context,
    set_spill_context,
    spill_output_if_needed,
)
from backend.services.tool_guard import (
    get_tool_guard_context,
    load_tool_guard_settings,
    reset_tool_guard_context,
    set_tool_guard_context,
)
from backend.services.interaction_manager import (
    interaction_manager,
    reset_interaction_context,
    set_interaction_context,
)
from backend.services.harness_logger import get_harness_logger, preview_text, short_id

logger = get_harness_logger("openagents.turn_engine")


# --- Exceptions ---
class ToolAdmissionRejectedError(Exception):
    """Raised when a tool call is rejected by the configured tool admission guard."""

    def __init__(self, tool_name: str, reason: Optional[str] = None):
        self.tool_name = tool_name
        self.reason = reason or f"Tool '{tool_name}' was rejected by admission guard."
        super().__init__(self.reason)


# --- Type Aliases ---
WsCallback = Optional[Callable[[websocket_message], Awaitable[Any]]]
EvaluatorFn = Callable[[str, str], Union[bool, str, Awaitable[Union[bool, str]]]]
ToolGuardFn = Callable[
    [str, Any, Dict[str, Any]],
    Union[
        bool,
        Tuple[bool, Optional[str]],
        Awaitable[Union[bool, Tuple[bool, Optional[str]]]],
    ],
]


# --- Data Models ---
class PromptSnapshot(BaseModel):
    """Immutable snapshot of the prompt sections and context entering a step."""

    step_index: int
    agent_name: str
    user_prompt: str
    system_prompt: Optional[str] = None
    prompt_sections: Dict[str, Any] = Field(default_factory=dict)
    context_count: int = 0
    history_count: int = 0
    captured_at: str = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
    )


class ToolCallRecord(BaseModel):
    """Tracks a single tool invocation and its admission/execution lifecycle."""

    tool_name: str
    tool_input: Optional[str] = None
    admitted: bool = True
    admission_reason: Optional[str] = None
    status: str = "pending"  # pending | approved | rejected | completed | error
    output: Optional[str] = None
    error: Optional[str] = None
    spilled: bool = False
    spill_path: Optional[str] = None
    original_chars: Optional[int] = None


class StepResult(BaseModel):
    """Structured outcome of a single TurnEngine step."""

    step_index: int
    agent_name: str
    response: str = ""
    has_tool_calls: bool = False
    tool_calls: List[ToolCallRecord] = Field(default_factory=list)
    evaluation_verdict: str = "Proceed"  # Proceed | Redo | Error
    should_continue: bool = False
    status: str = "completed"  # completed | redo | failed
    error: Optional[str] = None
    is_config_error: bool = False
    prompt_snapshot: Optional[PromptSnapshot] = None


class TurnResult(BaseModel):
    """Structured outcome of a complete TurnEngine turn."""

    turn_id: str
    session_id: Optional[str] = None
    status: str = "completed"  # completed | failed | cancelled
    steps_taken: int = 0
    step_results: List[StepResult] = Field(default_factory=list)
    final_response: str = ""
    error: Optional[str] = None


# --- Helpers ---
def is_agent_config_error(error_str: str) -> bool:
    """Determine if an error string is likely an LLM/provider configuration issue."""
    error_lower = error_str.lower()
    keywords = [
        "api_key", "api key", "auth", "unauthorized", "quota", "limit",
        "unreachable", "connection", "timeout", "model", "not found",
        "does not exist", "404", "status code", "refused", "rate", "token",
        "invalid", "forbidden", "dns", "proxy", "bad request", "service unavailable",
    ]
    return any(kw in error_lower for kw in keywords)


async def _maybe_await(result: Any) -> Any:
    if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
        return await result
    return result


def _extract_thought_and_text(chunk: Any) -> Tuple[str, str]:
    """Extract optional reasoning/thought text and visible content from a model chunk."""
    thought = ""
    text = ""

    additional_kwargs = getattr(chunk, "additional_kwargs", None) or {}
    if isinstance(additional_kwargs, dict):
        reasoning = additional_kwargs.get("reasoning_content") or additional_kwargs.get("thought")
        if isinstance(reasoning, str):
            thought += reasoning

    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        text += content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                text += part
            elif isinstance(part, dict):
                part_type = part.get("type", "")
                if part_type in ("thinking", "reasoning"):
                    thought += str(part.get("thinking") or part.get("text") or "")
                elif part_type == "text":
                    text += str(part.get("text") or "")

    return thought, text


# --- TurnEngine ---
class TurnEngine:
    """
    Explicit Turn & Step lifecycle engine.

    Separates execution into formal Turns (one user request) and Steps
    (one agent/LLM invocation + tool admission/execution + evaluation),
    persisting typed SessionEvents and streaming WebSocket updates.
    """

    def __init__(
        self,
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        callback: WsCallback = None,
        max_steps: int = 3,
        tool_guard: Optional[ToolGuardFn] = None,
        evaluator: Optional[EvaluatorFn] = None,
        retry_on_config_error: bool = False,
        initial_step_index: int = 0,
        spill_threshold: int = DEFAULT_SPILL_THRESHOLD,
        compactor: Optional[ContextCompactor] = None,
        compacted_state: Optional[str] = None,
        permission_preset: Optional[str] = None,
        base_directory: Optional[str] = None,
    ):
        self.session_id = session_id
        self.turn_id = turn_id or str(uuid.uuid4())
        self.callback = callback
        self.max_steps = max(1, max_steps)
        self.tool_guard = tool_guard
        self.evaluator = evaluator
        self.retry_on_config_error = retry_on_config_error
        self._step_counter = initial_step_index
        self.spill_threshold = spill_threshold
        self.compactor = compactor or create_configured_compactor()
        self.compacted_state = compacted_state or ""
        self.permission_preset = permission_preset
        self.base_directory = base_directory

    def next_step_index(self) -> int:
        self._step_counter += 1
        return self._step_counter

    async def _emit_ws(self, message: websocket_message) -> None:
        if self.callback:
            if self.session_id and not message.session_id:
                message.session_id = self.session_id
            await self.callback(message)

    async def _record_event(
        self,
        event_type: SessionEventType,
        payload: Optional[Dict[str, Any]] = None,
        step_index: Optional[int] = None,
        agent_name: Optional[str] = None,
    ) -> None:
        await session_event_service.record_event_async(
            session_id=self.session_id,
            turn_id=self.turn_id,
            step_index=step_index,
            event_type=event_type,
            agent_name=agent_name,
            payload=payload,
        )

    async def start_turn(
        self,
        prompt: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Record turn/start event and return the turn_id."""
        payload = {"prompt": prompt}
        if metadata:
            payload.update(metadata)
        await self._record_event(SessionEventType.TURN_START, payload=payload)
        logger.info(
            "[session=%s] TURN START    | turn_id=%s | prompt=%s",
            short_id(self.session_id),
            short_id(self.turn_id),
            preview_text(prompt, 100),
        )
        return self.turn_id

    async def end_turn(
        self,
        status: str = "completed",
        steps_taken: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        """Record turn/end event."""
        logger.info(
            "[session=%s] TURN END      | turn_id=%s | status=%s%s",
            short_id(self.session_id),
            short_id(self.turn_id),
            status,
            f" | error={preview_text(error, 100)}" if error else "",
        )
        await self._record_event(
            SessionEventType.TURN_END,
            payload={
                "status": status,
                "steps_taken": steps_taken if steps_taken is not None else self._step_counter,
                "error": error,
            },
        )

    async def admit_tool(
        self,
        tool_name: str,
        tool_input: Any,
        step_index: int,
        agent_name: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Run the two-phase tool admission check for a tool invocation.
        Records tool/admission_requested and tool/approved or tool/rejected.
        """
        input_preview = str(tool_input)[:1000] if tool_input is not None else ""
        await self._record_event(
            SessionEventType.TOOL_ADMISSION_REQUESTED,
            step_index=step_index,
            agent_name=agent_name,
            payload={"tool_name": tool_name, "input": input_preview},
        )

        allowed = True
        reason: Optional[str] = None
        if self.tool_guard is not None:
            guard_res = await _maybe_await(
                self.tool_guard(tool_name, tool_input, context or {})
            )
            if isinstance(guard_res, tuple):
                allowed, reason = bool(guard_res[0]), guard_res[1]
            else:
                allowed = bool(guard_res)

        if allowed:
            await self._record_event(
                SessionEventType.TOOL_APPROVED,
                step_index=step_index,
                agent_name=agent_name,
                payload={"tool_name": tool_name, "reason": reason},
            )
        else:
            await self._record_event(
                SessionEventType.TOOL_REJECTED,
                step_index=step_index,
                agent_name=agent_name,
                payload={"tool_name": tool_name, "reason": reason or "Rejected by tool guard"},
            )

        return allowed, reason

    async def _evaluate(self, prompt: str, response: str) -> Tuple[bool, str]:
        """Evaluate step output and return (passed, verdict_label)."""
        if self.evaluator is None:
            return True, "Proceed"

        res = await _maybe_await(self.evaluator(prompt, response))
        if isinstance(res, bool):
            return res, ("Proceed" if res else "Redo")
        verdict = str(res).strip()
        passed = verdict.lower() == "proceed"
        return passed, ("Proceed" if passed else "Redo")

    def build_prompt_snapshot(
        self,
        step_index: int,
        agent_name: str,
        user_prompt: str,
        system_prompt: Optional[str] = None,
        prompt_sections: Optional[Dict[str, Any]] = None,
        context: Optional[List[Dict[str, Any]]] = None,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> PromptSnapshot:
        return PromptSnapshot(
            step_index=step_index,
            agent_name=agent_name,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            prompt_sections=dict(prompt_sections) if prompt_sections else {},
            context_count=len(context) if context else 0,
            history_count=len(history) if history else 0,
        )

    async def compact_context(
        self,
        context: Optional[List[Dict[str, Any]]] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        step_index: Optional[int] = None,
        agent_name: Optional[str] = None,
        existing_summary: Optional[str] = None,
    ) -> CompactionResult:
        """Compact completed subtasks and prune stale tool payloads, recording an audit event."""
        result = await self.compactor.compact(
            context=context,
            history=history,
            existing_summary=existing_summary if existing_summary is not None else self.compacted_state,
        )
        if result.compacted:
            self.compacted_state = result.system_state_block
            await self._record_event(
                SessionEventType.CONTEXT_COMPACTED,
                step_index=step_index,
                agent_name=agent_name,
                payload={
                    "compacted_subtask_count": result.compacted_subtask_count,
                    "pruned_history_count": result.pruned_history_count,
                    "pruned_tool_payloads": result.pruned_tool_payloads,
                    "original_chars": result.original_chars,
                    "compacted_chars": result.compacted_chars,
                    "chars_saved": result.chars_saved,
                    "system_state_preview": result.system_state_block[:500],
                },
            )
        return result

    async def execute_step(
        self,
        agent: Any,
        prompt: str,
        step_index: int,
        context: Optional[List[Dict[str, Any]]] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
        prompt_sections: Optional[Dict[str, Any]] = None,
        recursion_limit: int = 25,
        compacted_state: Optional[str] = None,
    ) -> StepResult:
        """
        Execute a single bounded step against a LangGraph/LangChain agent:
        1. Snapshot prompt sections and record step/start
        2. Stream typed events (thought/chunk, message/chunk, tool admission & execution)
        3. Evaluate response and record step/end
        """
        agent_name = getattr(agent, "name", None) or "Agent"
        effective_compacted = compacted_state if compacted_state is not None else self.compacted_state
        prompt_parts: List[str] = []
        if self.base_directory and self.base_directory not in prompt:
            prompt_parts.append(
                f"ACTIVE WORKSPACE DIRECTORY: {self.base_directory}\n"
                "Always use this directory as the current folder/workspace unless another path is explicitly specified. "
                "Do NOT ask the user which base directory to use."
            )
        if effective_compacted and effective_compacted not in prompt:
            prompt_parts.append(effective_compacted)
        turn_answers = interaction_manager.get_turn_answers(self.turn_id)
        if turn_answers:
            qa_lines = []
            for qa in turn_answers:
                ans_parts = []
                if qa.get("answers"):
                    ans_parts.append(f"Selected: {', '.join(str(a) for a in qa['answers'])}")
                if qa.get("custom_text"):
                    ans_parts.append(f"Custom: {qa['custom_text']}")
                ans_str = "; ".join(ans_parts) if ans_parts else "No selection"
                qa_lines.append(f"- Q: {qa.get('question')} -> {ans_str}")
            prompt_parts.append(
                "USER ANSWERS ALREADY PROVIDED IN THIS TURN (DO NOT ASK THESE AGAIN; USE THEM DIRECTLY):\n"
                + "\n".join(qa_lines)
            )
        prompt_parts.append(prompt)
        effective_prompt = "\n\n".join(prompt_parts)

        snapshot_sections = dict(prompt_sections) if prompt_sections else {}
        if self.base_directory:
            snapshot_sections["base_directory"] = self.base_directory
        if effective_compacted:
            snapshot_sections["compacted"] = True
            snapshot_sections["compacted_chars"] = len(effective_compacted)

        snapshot = self.build_prompt_snapshot(
            step_index=step_index,
            agent_name=agent_name,
            user_prompt=effective_prompt,
            system_prompt=system_prompt,
            prompt_sections=snapshot_sections,
            context=context,
            history=history,
        )

        await self._record_event(
            SessionEventType.STEP_START,
            step_index=step_index,
            agent_name=agent_name,
            payload={
                "prompt": prompt,
                "prompt_snapshot": snapshot.model_dump(),
            },
        )
        logger.info(
            "[session=%s step=%s] STEP START    | agent=%s | preset=%s | prompt=%s",
            short_id(self.session_id),
            step_index,
            agent_name,
            self.permission_preset or "configured",
            preview_text(prompt, 100),
        )

        response_text = ""
        tool_records: List[ToolCallRecord] = []
        active_tools: Dict[str, ToolCallRecord] = {}
        spill_token = set_spill_context(
            session_id=self.session_id,
            turn_id=self.turn_id,
            step_index=step_index,
            agent_name=agent_name,
            threshold=self.spill_threshold,
        )
        guard_settings = load_tool_guard_settings()
        guard_token = set_tool_guard_context(
            session_id=self.session_id,
            turn_id=self.turn_id,
            step_index=step_index,
            agent_name=agent_name,
            preset=self.permission_preset or guard_settings.preset,
            base_directory=self.base_directory,
            callback=self.callback,
            timeout_seconds=guard_settings.approval_timeout_seconds,
            require_approval_for_destructive_commands=guard_settings.require_approval_for_destructive_commands,
        )
        interaction_token = set_interaction_context(
            session_id=self.session_id,
            turn_id=self.turn_id,
            step_index=step_index,
            agent_name=agent_name,
            callback=self.callback,
        )

        try:
            async for event in agent.astream_events(
                {"messages": [("user", effective_prompt)]},
                version="v2",
                config={"recursion_limit": recursion_limit},
            ):
                kind = event.get("event")

                if kind == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk")
                    if chunk is None:
                        continue
                    thought, text = _extract_thought_and_text(chunk)

                    if thought:
                        await self._record_event(
                            SessionEventType.THOUGHT_CHUNK,
                            step_index=step_index,
                            agent_name=agent_name,
                            payload={"chunk": thought},
                        )

                    if text:
                        response_text += text
                        await self._record_event(
                            SessionEventType.MESSAGE_CHUNK,
                            step_index=step_index,
                            agent_name=agent_name,
                            payload={"chunk": text},
                        )
                        await self._emit_ws(
                            websocket_message(
                                type="content_chunk",
                                agent_name=agent_name,
                                chunk=text,
                                step=step_index,
                            )
                        )

                elif kind == "on_tool_start":
                    tool_name = event.get("name") or "unknown_tool"
                    run_id = str(event.get("run_id") or f"{tool_name}:{len(tool_records)}")
                    tool_input = event.get("data", {}).get("input", "")

                    if self.tool_guard is not None:
                        allowed, reason = await self.admit_tool(
                            tool_name=tool_name,
                            tool_input=tool_input,
                            step_index=step_index,
                            agent_name=agent_name,
                            context={"prompt": prompt},
                        )
                    else:
                        allowed, reason = True, None

                    record = ToolCallRecord(
                        tool_name=tool_name,
                        tool_input=str(tool_input)[:1000],
                        admitted=allowed,
                        admission_reason=reason,
                        status="approved" if allowed else "rejected",
                    )
                    tool_records.append(record)
                    active_tools[run_id] = record

                    if not allowed:
                        raise ToolAdmissionRejectedError(tool_name, reason)

                    logger.info(
                        "[session=%s step=%s] TOOL START    | agent=%s | tool=%s | input=%s",
                        short_id(self.session_id),
                        step_index,
                        agent_name,
                        tool_name,
                        preview_text(tool_input, 100),
                    )
                    await self._record_event(
                        SessionEventType.TOOL_EXECUTION_START,
                        step_index=step_index,
                        agent_name=agent_name,
                        payload={
                            "tool_name": tool_name,
                            "input": str(tool_input)[:1000],
                        },
                    )
                    await self._emit_ws(
                        websocket_message(
                            type="status",
                            content=f"Agent {agent_name} is running tool: {tool_name}...",
                            step=step_index,
                        )
                    )

                elif kind == "on_tool_end":
                    tool_name = event.get("name") or "unknown_tool"
                    run_id = str(event.get("run_id") or "")
                    tool_output = event.get("data", {}).get("output")
                    raw_output = getattr(tool_output, "content", tool_output)
                    output_str = "" if raw_output is None else str(raw_output)

                    spill_rec: Optional[SpillRecord] = None
                    spill_ctx = get_spill_context()
                    if spill_ctx is not None:
                        for idx, rec in enumerate(spill_ctx.spilled_records):
                            if rec.tool_name == tool_name:
                                spill_rec = spill_ctx.spilled_records.pop(idx)
                                break

                    if spill_rec is None and tool_name != "read_spill_slice":
                        spill_res = spill_output_if_needed(
                            output=output_str,
                            tool_name=tool_name,
                            session_id=self.session_id,
                            threshold=self.spill_threshold,
                        )
                        if spill_res.spilled:
                            output_str = spill_res.content
                            spill_rec = spill_res.record

                    if run_id in active_tools:
                        active_tools[run_id].status = "completed"
                        active_tools[run_id].output = output_str[:2000]
                        if spill_rec is not None:
                            active_tools[run_id].spilled = True
                            active_tools[run_id].spill_path = spill_rec.spill_path
                            active_tools[run_id].original_chars = spill_rec.original_chars

                    if spill_rec is not None:
                        await self._record_event(
                            SessionEventType.TOOL_SPILLED,
                            step_index=step_index,
                            agent_name=agent_name,
                            payload={
                                "tool_name": tool_name,
                                "spill_id": spill_rec.spill_id,
                                "spill_path": spill_rec.spill_path,
                                "original_chars": spill_rec.original_chars,
                                "original_lines": spill_rec.original_lines,
                                "preview_chars": spill_rec.preview_chars,
                                "threshold": spill_rec.threshold,
                            },
                        )

                    logger.info(
                        "[session=%s step=%s] TOOL END      | agent=%s | tool=%s | output_chars=%d | spilled=%s",
                        short_id(self.session_id),
                        step_index,
                        agent_name,
                        tool_name,
                        len(output_str),
                        spill_rec is not None,
                    )
                    await self._record_event(
                        SessionEventType.TOOL_EXECUTION_END,
                        step_index=step_index,
                        agent_name=agent_name,
                        payload={
                            "tool_name": tool_name,
                            "status": "completed",
                            "output": output_str[:2000],
                            "spilled": spill_rec is not None,
                        },
                    )
                    await self._emit_ws(
                        websocket_message(
                            type="tool_output",
                            agent_name=agent_name,
                            content=output_str,
                            step=step_index,
                        )
                    )

                elif kind == "on_tool_error":
                    tool_name = event.get("name") or "unknown_tool"
                    run_id = str(event.get("run_id") or "")
                    tool_error = event.get("data", {}).get("error")
                    error_str = str(tool_error)

                    if run_id in active_tools:
                        active_tools[run_id].status = "error"
                        active_tools[run_id].error = error_str

                    logger.info(
                        "[session=%s step=%s] TOOL END      | agent=%s | tool=%s | output_chars=%d | spilled=%s",
                        short_id(self.session_id),
                        step_index,
                        agent_name,
                        tool_name,
                        len(output_str),
                        spill_rec is not None,
                    )
                    await self._record_event(
                        SessionEventType.TOOL_EXECUTION_END,
                        step_index=step_index,
                        agent_name=agent_name,
                        payload={
                            "tool_name": tool_name,
                            "status": "error",
                            "error": error_str,
                        },
                    )
                    await self._emit_ws(
                        websocket_message(
                            type="tool_error",
                            agent_name=agent_name,
                            content=error_str,
                            step=step_index,
                        )
                    )

            passed, verdict = await self._evaluate(prompt, response_text)
            step_status = "completed" if passed else "redo"
            should_continue = not passed

            logger.info(
                "[session=%s step=%s] STEP END      | agent=%s | status=%s | verdict=%s | tools=%d | response_chars=%d",
                short_id(self.session_id),
                step_index,
                agent_name,
                step_status,
                verdict,
                len(tool_records),
                len(response_text),
            )
            await self._record_event(
                SessionEventType.STEP_END,
                step_index=step_index,
                agent_name=agent_name,
                payload={
                    "status": step_status,
                    "evaluation": verdict,
                    "has_tool_calls": len(tool_records) > 0,
                    "tool_count": len(tool_records),
                    "response": response_text,
                },
            )

            return StepResult(
                step_index=step_index,
                agent_name=agent_name,
                response=response_text,
                has_tool_calls=len(tool_records) > 0,
                tool_calls=tool_records,
                evaluation_verdict=verdict,
                should_continue=should_continue,
                status=step_status,
                prompt_snapshot=snapshot,
            )

        except ToolAdmissionRejectedError as exc:
            error_str = str(exc)
            logger.warning(
                "[session=%s step=%s] STEP END      | agent=%s | status=failed | verdict=Error | tools=%d | response_chars=%d | error=%s",
                short_id(self.session_id),
                step_index,
                agent_name,
                len(tool_records),
                len(response_text),
                preview_text(error_str, 160),
            )
            await self._record_event(
                SessionEventType.STEP_END,
                step_index=step_index,
                agent_name=agent_name,
                payload={
                    "status": "failed",
                    "error": error_str,
                    "rejected_tool": exc.tool_name,
                },
            )
            await self._emit_ws(
                websocket_message(
                    type="tool_error",
                    agent_name=agent_name,
                    content=error_str,
                    step=step_index,
                )
            )
            return StepResult(
                step_index=step_index,
                agent_name=agent_name,
                response=response_text,
                has_tool_calls=len(tool_records) > 0,
                tool_calls=tool_records,
                evaluation_verdict="Error",
                should_continue=False,
                status="failed",
                error=error_str,
                is_config_error=False,
                prompt_snapshot=snapshot,
            )

        except Exception as exc:
            error_str = str(exc)
            config_err = is_agent_config_error(error_str)
            logger.error(
                "[session=%s step=%s] STEP END      | agent=%s | status=failed | verdict=Error | tools=%d | response_chars=%d | error=%s",
                short_id(self.session_id),
                step_index,
                agent_name,
                len(tool_records),
                len(response_text),
                preview_text(error_str, 160),
            )
            await self._record_event(
                SessionEventType.STEP_END,
                step_index=step_index,
                agent_name=agent_name,
                payload={
                    "status": "failed",
                    "error": error_str,
                    "is_config_error": config_err,
                },
            )
            await self._emit_ws(
                websocket_message(
                    type="agent_error" if config_err else "error",
                    agent_name=agent_name,
                    content=error_str,
                    step=step_index,
                )
            )
            should_continue = (not config_err) or self.retry_on_config_error
            return StepResult(
                step_index=step_index,
                agent_name=agent_name,
                response=response_text,
                has_tool_calls=len(tool_records) > 0,
                tool_calls=tool_records,
                evaluation_verdict="Error",
                should_continue=should_continue,
                status="failed",
                error=error_str,
                is_config_error=config_err,
                prompt_snapshot=snapshot,
            )
        finally:
            reset_interaction_context(interaction_token)
            reset_tool_guard_context(guard_token)
            reset_spill_context(spill_token)

    async def run_agent_steps(
        self,
        agent: Any,
        prompt: str,
        context: List[Dict[str, Any]],
        history: Optional[List[Dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
        prompt_sections: Optional[Dict[str, Any]] = None,
        max_steps: Optional[int] = None,
        start_step_index: Optional[int] = None,
    ) -> Tuple[bool, List[StepResult]]:
        """
        Run bounded step iterations for an agent until evaluation succeeds,
        a non-retryable error occurs, or max_steps is reached.
        """
        agent_name = getattr(agent, "name", None) or "Agent"
        limit = max(1, max_steps if max_steps is not None else self.max_steps)
        step_results: List[StepResult] = []
        active_history = list(history) if history is not None else None

        active_prompt = prompt
        for attempt in range(limit):
            if start_step_index is not None and attempt == 0:
                step_idx = start_step_index
                if step_idx > self._step_counter:
                    self._step_counter = step_idx
            else:
                step_idx = self.next_step_index()

            if self.compactor.needs_compaction(context, active_history):
                compaction = await self.compact_context(
                    context=context,
                    history=active_history,
                    step_index=step_idx,
                    agent_name=agent_name,
                )
                if compaction.compacted:
                    context[:] = compaction.retained_context
                    if active_history is not None:
                        active_history = compaction.retained_history

            step_result = await self.execute_step(
                agent=agent,
                prompt=active_prompt,
                step_index=step_idx,
                context=context,
                history=active_history,
                system_prompt=system_prompt,
                prompt_sections=prompt_sections,
                compacted_state=self.compacted_state,
            )
            step_results.append(step_result)

            if step_result.status == "completed":
                context.append(
                    {
                        "id": str(uuid.uuid1()),
                        "agent_name": agent_name,
                        "response": step_result.response,
                    }
                )
                if step_result.response and step_result.response.strip():
                    await self._emit_ws(
                        websocket_message(
                            type="agent_response",
                            agent_name=agent_name,
                            content=step_result.response,
                            step=step_idx,
                        )
                    )
                return True, step_results

            if not step_result.should_continue:
                return False, step_results

            if step_result.response:
                active_prompt = (
                    f"{prompt}\n\n"
                    f"PREVIOUS ATTEMPT OUTPUT (incomplete—finish remaining work without repeating answered questions):\n"
                    f"{step_result.response}"
                )

        return False, step_results

    async def run_turn(
        self,
        agent: Any,
        prompt: str,
        context: Optional[List[Dict[str, Any]]] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
        prompt_sections: Optional[Dict[str, Any]] = None,
        max_steps: Optional[int] = None,
        manage_turn_events: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TurnResult:
        """
        Execute a complete standalone Turn (turn/start -> steps -> turn/end) for an agent.
        """
        ctx = context if context is not None else []
        if manage_turn_events:
            await self.start_turn(prompt=prompt, metadata=metadata)

        turn_status = "completed"
        turn_error: Optional[str] = None
        step_results: List[StepResult] = []
        final_response = ""

        try:
            ok, step_results = await self.run_agent_steps(
                agent=agent,
                prompt=prompt,
                context=ctx,
                history=history,
                system_prompt=system_prompt,
                prompt_sections=prompt_sections,
                max_steps=max_steps,
            )
            if ok and step_results:
                final_response = step_results[-1].response
            else:
                turn_status = "failed"
                if step_results and step_results[-1].error:
                    turn_error = step_results[-1].error
                else:
                    turn_error = "Agent failed to complete within max_steps."
        except asyncio.CancelledError:
            turn_status = "cancelled"
            turn_error = "Turn cancelled."
            raise
        except Exception as exc:
            turn_status = "failed"
            turn_error = str(exc)
        finally:
            if manage_turn_events:
                await self.end_turn(
                    status=turn_status,
                    steps_taken=len(step_results),
                    error=turn_error,
                )

        return TurnResult(
            turn_id=self.turn_id,
            session_id=self.session_id,
            status=turn_status,
            steps_taken=len(step_results),
            step_results=step_results,
            final_response=final_response,
            error=turn_error,
        )

    async def run_chat_step(
        self,
        model: Any,
        messages: List[Any],
        user_prompt: str,
        agent_name: str = "Coordinator (Chat)",
        step_index: Optional[int] = None,
        system_prompt: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> StepResult:
        """
        Execute a single streaming LLM chat step without tool calls.
        """
        idx = step_index if step_index is not None else self.next_step_index()
        if idx > self._step_counter:
            self._step_counter = idx

        snapshot = self.build_prompt_snapshot(
            step_index=idx,
            agent_name=agent_name,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            history=history,
        )

        await self._record_event(
            SessionEventType.STEP_START,
            step_index=idx,
            agent_name=agent_name,
            payload={"prompt": user_prompt, "prompt_snapshot": snapshot.model_dump()},
        )

        response_content = ""
        try:
            async for chunk in model.astream(messages):
                thought, text = _extract_thought_and_text(chunk)
                if thought:
                    await self._record_event(
                        SessionEventType.THOUGHT_CHUNK,
                        step_index=idx,
                        agent_name=agent_name,
                        payload={"chunk": thought},
                    )
                if text:
                    response_content += text
                    await self._record_event(
                        SessionEventType.MESSAGE_CHUNK,
                        step_index=idx,
                        agent_name=agent_name,
                        payload={"chunk": text},
                    )
                    await self._emit_ws(
                        websocket_message(
                            type="content_chunk",
                            agent_name=agent_name,
                            chunk=text,
                            step=idx,
                        )
                    )

            logger.info(
                "[session=%s step=%s] STEP END      | agent=%s | status=completed | verdict=Proceed | tools=0 | response_chars=%d",
                short_id(self.session_id),
                idx,
                agent_name,
                len(response_content),
            )
            await self._record_event(
                SessionEventType.STEP_END,
                step_index=idx,
                agent_name=agent_name,
                payload={"status": "completed", "response": response_content},
            )
            await self._emit_ws(
                websocket_message(
                    type="agent_response",
                    agent_name=agent_name,
                    content=response_content,
                    step=idx,
                )
            )
            await self._emit_ws(
                websocket_message(type="complete", content="Chat completed.")
            )
            return StepResult(
                step_index=idx,
                agent_name=agent_name,
                response=response_content,
                should_continue=False,
                status="completed",
                prompt_snapshot=snapshot,
            )
        except Exception as exc:
            error_msg = f"Chat error: {str(exc)}"
            logger.error(
                "[session=%s step=%s] STEP END      | agent=%s | status=failed | verdict=Error | tools=0 | response_chars=%d | error=%s",
                short_id(self.session_id),
                idx,
                agent_name,
                len(response_content),
                preview_text(error_msg, 160),
            )
            await self._record_event(
                SessionEventType.STEP_END,
                step_index=idx,
                agent_name=agent_name,
                payload={"status": "failed", "error": error_msg},
            )
            await self._emit_ws(
                websocket_message(type="error", content=error_msg, step=idx)
            )
            return StepResult(
                step_index=idx,
                agent_name=agent_name,
                response=response_content,
                should_continue=False,
                status="failed",
                error=error_msg,
                is_config_error=is_agent_config_error(str(exc)),
                prompt_snapshot=snapshot,
            )
