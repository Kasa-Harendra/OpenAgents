import asyncio
import contextvars
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Union

from backend.models.models import SessionEventType, websocket_message
from backend.services import session_event_service
from backend.services.harness_logger import get_harness_logger, preview_text, short_id

logger = get_harness_logger("openagents.interaction_manager")

DEFAULT_QUESTION_TIMEOUT_SECONDS = 300


def normalize_question_options(
    options: Optional[Sequence[Union[str, Dict[str, Any]]]]
) -> List[Dict[str, Optional[str]]]:
    """Normalize string or dict options into {id, label, description} dicts."""
    normalized: List[Dict[str, Optional[str]]] = []
    if not options:
        return normalized

    for idx, opt in enumerate(options):
        if isinstance(opt, str):
            label = opt.strip()
            if label:
                normalized.append(
                    {
                        "id": label,
                        "label": label,
                        "description": None,
                    }
                )
        elif isinstance(opt, dict):
            raw_label = opt.get("label") or opt.get("name") or opt.get("value") or opt.get("id")
            if raw_label is None:
                continue
            label = str(raw_label).strip()
            if not label:
                continue
            opt_id = str(opt.get("id") or opt.get("value") or label)
            desc = opt.get("description")
            normalized.append(
                {
                    "id": opt_id,
                    "label": label,
                    "description": str(desc).strip() if desc is not None and str(desc).strip() else None,
                }
            )
        else:
            label = str(opt).strip()
            if label:
                normalized.append(
                    {
                        "id": f"opt_{idx}",
                        "label": label,
                        "description": None,
                    }
                )
    return normalized


@dataclass
class PendingQuestion:
    """In-flight user clarification question waiting on an asyncio.Future."""

    question_id: str
    session_id: Optional[str]
    agent_name: str
    question: str
    options: List[Dict[str, Optional[str]]]
    multi_select: bool
    allow_custom: bool
    future: asyncio.Future


class InteractionManager:
    """Coordinates mid-execution interactive user questions via asyncio.Future."""

    def __init__(self) -> None:
        self._pending: Dict[str, PendingQuestion] = {}
        self._turn_answers: Dict[str, List[Dict[str, Any]]] = {}

    def get_turn_answers(self, turn_id: Optional[str]) -> List[Dict[str, Any]]:
        if not turn_id:
            return []
        return list(self._turn_answers.get(turn_id, []))

    def clear_turn_answers(self, turn_id: Optional[str]) -> None:
        if turn_id:
            self._turn_answers.pop(turn_id, None)

    def get_pending(self, question_id: str) -> Optional[PendingQuestion]:
        return self._pending.get(question_id)

    def get_pending_for_session(self, session_id: Optional[str]) -> List[PendingQuestion]:
        if not session_id:
            return []
        return [q for q in self._pending.values() if q.session_id == session_id]

    async def ask_question(
        self,
        *,
        session_id: Optional[str],
        turn_id: Optional[str] = None,
        step_index: Optional[int] = None,
        agent_name: str = "Agent",
        question: str,
        options: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
        multi_select: bool = False,
        allow_custom: bool = True,
        callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None,
        timeout_seconds: int = DEFAULT_QUESTION_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        if callback is None:
            return {
                "status": "unavailable",
                "answers": [],
                "custom_text": None,
                "message": "No interactive UI callback is available to ask the user.",
            }

        normalized_options = normalize_question_options(options)
        question_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()

        pending = PendingQuestion(
            question_id=question_id,
            session_id=session_id,
            agent_name=agent_name,
            question=question,
            options=normalized_options,
            multi_select=multi_select,
            allow_custom=allow_custom,
            future=future,
        )
        self._pending[question_id] = pending

        logger.info(
            "[session=%s step=%s] QUESTION ASK  | question_id=%s | agent=%s | options=%d | multi=%s | q=%s",
            short_id(session_id),
            step_index if step_index is not None else "-",
            short_id(question_id),
            agent_name,
            len(normalized_options),
            multi_select,
            preview_text(question, 100),
        )

        try:
            await session_event_service.record_event_async(
                session_id=session_id,
                turn_id=turn_id,
                step_index=step_index,
                event_type=SessionEventType.USER_QUESTION_ASKED,
                agent_name=agent_name,
                payload={
                    "question_id": question_id,
                    "question": question,
                    "options": normalized_options,
                    "multi_select": multi_select,
                    "allow_custom": allow_custom,
                },
            )

            await callback(
                websocket_message(
                    type="user_question",
                    session_id=session_id,
                    agent_name=agent_name,
                    step=step_index,
                    content={
                        "question_id": question_id,
                        "question": question,
                        "options": normalized_options,
                        "multi_select": multi_select,
                        "allow_custom": allow_custom,
                    },
                )
            )

            try:
                result = await asyncio.wait_for(future, timeout=timeout_seconds)
            except asyncio.TimeoutError:
                logger.warning(
                    "[session=%s] QUESTION TIMEOUT | question_id=%s | timed out after %ss",
                    short_id(session_id),
                    short_id(question_id),
                    timeout_seconds,
                )
                return {
                    "status": "timed_out",
                    "answers": [],
                    "custom_text": None,
                    "message": f"User did not answer within {timeout_seconds}s.",
                }

            if turn_id:
                self._turn_answers.setdefault(turn_id, []).append(
                    {
                        "question": question,
                        "answers": result.get("answers", []),
                        "custom_text": result.get("custom_text"),
                    }
                )

            await session_event_service.record_event_async(
                session_id=session_id,
                turn_id=turn_id,
                step_index=step_index,
                event_type=SessionEventType.USER_QUESTION_ANSWERED,
                agent_name=agent_name,
                payload={
                    "question_id": question_id,
                    "answers": result.get("answers", []),
                    "custom_text": result.get("custom_text"),
                },
            )
            return result
        finally:
            self._pending.pop(question_id, None)

    def resolve_question(
        self,
        question_id: str,
        *,
        answers: Optional[List[str]] = None,
        custom_text: Optional[str] = None,
    ) -> bool:
        pending = self._pending.get(question_id)
        if pending is None or pending.future.done():
            return False

        clean_answers = [str(a) for a in (answers or []) if str(a).strip()]
        clean_custom = (
            custom_text.strip()
            if isinstance(custom_text, str) and custom_text.strip()
            else None
        )
        pending.future.set_result(
            {
                "status": "answered",
                "answers": clean_answers,
                "custom_text": clean_custom,
            }
        )
        logger.info(
            "[session=%s] QUESTION ANS  | question_id=%s | answers=%s | custom=%s",
            short_id(pending.session_id),
            short_id(question_id),
            clean_answers,
            preview_text(clean_custom or "", 80) if clean_custom else None,
        )
        return True

    def cancel_session_questions(self, session_id: Optional[str]) -> int:
        if not session_id:
            return 0
        count = 0
        for pending in list(self._pending.values()):
            if pending.session_id == session_id:
                if not pending.future.done():
                    pending.future.cancel()
                self._pending.pop(pending.question_id, None)
                count += 1
        return count


interaction_manager = InteractionManager()


@dataclass
class InteractionContext:
    """Per-execution context for mid-turn user clarification."""

    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    step_index: Optional[int] = None
    agent_name: str = "Agent"
    callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None
    manager: InteractionManager = field(default_factory=lambda: interaction_manager)
    timeout_seconds: int = DEFAULT_QUESTION_TIMEOUT_SECONDS
    loop: Optional[asyncio.AbstractEventLoop] = None


_interaction_context_var: contextvars.ContextVar[Optional[InteractionContext]] = (
    contextvars.ContextVar("openagents_interaction_context", default=None)
)


def get_interaction_context() -> Optional[InteractionContext]:
    return _interaction_context_var.get()


def set_interaction_context(
    *,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: str = "Agent",
    callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None,
    manager: Optional[InteractionManager] = None,
    timeout_seconds: int = DEFAULT_QUESTION_TIMEOUT_SECONDS,
) -> contextvars.Token:
    try:
        running_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    ctx = InteractionContext(
        session_id=session_id,
        turn_id=turn_id,
        step_index=step_index,
        agent_name=agent_name,
        callback=callback,
        manager=manager or interaction_manager,
        timeout_seconds=timeout_seconds,
        loop=running_loop,
    )
    return _interaction_context_var.set(ctx)


def reset_interaction_context(token: contextvars.Token) -> None:
    _interaction_context_var.reset(token)
