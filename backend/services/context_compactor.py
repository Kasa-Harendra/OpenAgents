import asyncio
import inspect
import os
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, Union

from pydantic import BaseModel, Field

DEFAULT_KEEP_RECENT_SUBTASKS = int(os.environ.get("OPENAGENTS_COMPACT_KEEP_SUBTASKS", "2"))
DEFAULT_KEEP_RECENT_HISTORY = int(os.environ.get("OPENAGENTS_COMPACT_KEEP_HISTORY", "6"))
DEFAULT_MAX_CONTEXT_CHARS = int(os.environ.get("OPENAGENTS_COMPACT_CONTEXT_CHARS", "4000"))
DEFAULT_MAX_HISTORY_CHARS = int(os.environ.get("OPENAGENTS_COMPACT_HISTORY_CHARS", "6000"))
DEFAULT_TOOL_PAYLOAD_MAX_CHARS = int(os.environ.get("OPENAGENTS_COMPACT_TOOL_MAX_CHARS", "400"))
DEFAULT_SUMMARY_ITEM_MAX_CHARS = 240

COMPACT_BLOCK_START = "[COMPACTED SESSION STATE]"
COMPACT_BLOCK_END = "[/COMPACTED SESSION STATE]"

SummarizerFn = Callable[
    [List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]],
    Union[str, Awaitable[str]],
]


class CompactionResult(BaseModel):
    """Structured outcome of a ContextCompactor.compact() pass."""

    compacted: bool = False
    system_state_block: str = ""
    retained_context: List[Dict[str, Any]] = Field(default_factory=list)
    retained_history: List[Dict[str, Any]] = Field(default_factory=list)
    compacted_subtask_count: int = 0
    pruned_history_count: int = 0
    pruned_tool_payloads: int = 0
    original_chars: int = 0
    compacted_chars: int = 0
    chars_saved: int = 0


def _content_to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _truncate_head_tail(text: str, max_chars: int) -> str:
    """Compact long text while preserving both opening context and final outcome."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 20:
        return cleaned[:max_chars]
    half = (max_chars - 5) // 2
    return f"{cleaned[:half]} ... {cleaned[-half:]}"


def _is_tool_message(msg: Dict[str, Any]) -> bool:
    """Return True if a history entry represents an intermediate tool payload."""
    msg_type = str(msg.get("type") or "").lower()
    role = str(msg.get("role") or "").lower()
    return msg_type in ("tool_output", "tool_error", "tool_call") or role in ("tool", "tool_output")


def _prune_tool_payload(msg: Dict[str, Any], max_chars: int) -> Tuple[Dict[str, Any], bool]:
    """Return a copy of a tool message with bulky payload pruned to a compact stub."""
    content = _content_to_str(msg.get("content"))
    if len(content) <= max_chars:
        return dict(msg), False

    agent_name = msg.get("agentName") or msg.get("agent_name") or msg.get("role") or "Tool"
    preview = _truncate_head_tail(content, min(140, max(60, max_chars // 2)))
    omitted = max(0, len(content) - len(preview))
    pruned_msg = dict(msg)
    pruned_msg["content"] = f"[Pruned stale tool output from {agent_name}: {preview} ({omitted} chars omitted)]"
    pruned_msg["_pruned"] = True
    return pruned_msg, True


def _strip_block_markers(summary: Optional[str]) -> List[str]:
    """Extract inner body lines from an existing compacted state block."""
    if not summary:
        return []
    lines = []
    for raw_line in summary.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped in (COMPACT_BLOCK_START, COMPACT_BLOCK_END):
            continue
        lines.append(raw_line.rstrip())
    return lines


def _format_state_block(lines: Sequence[str]) -> str:
    body = "\n".join(line for line in lines if line.strip())
    if not body:
        return ""
    return f"{COMPACT_BLOCK_START}\n{body}\n{COMPACT_BLOCK_END}"


def _chars_in_records(records: Sequence[Dict[str, Any]], key: str) -> int:
    return sum(len(_content_to_str(item.get(key))) for item in records)


def _summarize_deterministic(
    older_subtasks: Sequence[Dict[str, Any]],
    older_history: Sequence[Dict[str, Any]],
    existing_summary: Optional[str] = None,
) -> str:
    """Build a deterministic compact system state block from older subtasks and history."""
    lines = _strip_block_markers(existing_summary)

    if older_subtasks:
        if "Completed Subtasks:" not in lines:
            lines.append("Completed Subtasks:")
        for idx, item in enumerate(older_subtasks, start=1):
            agent = item.get("agent_name") or item.get("agent") or "Agent"
            subtask_desc = _content_to_str(item.get("subtask")).strip()
            response = _content_to_str(item.get("response")).strip()
            summary_text = _truncate_head_tail(response, DEFAULT_SUMMARY_ITEM_MAX_CHARS)
            if subtask_desc:
                subtask_short = _truncate_head_tail(subtask_desc, 100)
                lines.append(f"- [{agent}] ({subtask_short}) -> {summary_text}")
            else:
                lines.append(f"- [{agent}] {summary_text}")

    if older_history:
        if "Prior Conversation:" not in lines:
            lines.append("Prior Conversation:")
        for msg in older_history:
            role = str(msg.get("role") or "unknown").upper()
            content = _content_to_str(msg.get("content")).strip()
            if not content:
                continue
            if _is_tool_message(msg):
                agent = msg.get("agentName") or msg.get("agent_name") or "Tool"
                lines.append(f"- [TOOL:{agent}] {_truncate_head_tail(content, 120)}")
            else:
                lines.append(f"- {role}: {_truncate_head_tail(content, 160)}")

    return _format_state_block(lines)


class ContextCompactor:
    """
    Periodically summarizes completed subtasks into a compact system state block
    and prunes stale intermediate tool payloads before assembling the next step's prompt.
    """

    def __init__(
        self,
        keep_recent_subtasks: int = DEFAULT_KEEP_RECENT_SUBTASKS,
        keep_recent_history: int = DEFAULT_KEEP_RECENT_HISTORY,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_history_chars: int = DEFAULT_MAX_HISTORY_CHARS,
        tool_payload_max_chars: int = DEFAULT_TOOL_PAYLOAD_MAX_CHARS,
        summarizer: Optional[SummarizerFn] = None,
    ):
        self.keep_recent_subtasks = max(0, keep_recent_subtasks)
        self.keep_recent_history = max(0, keep_recent_history)
        self.max_context_chars = max(200, max_context_chars)
        self.max_history_chars = max(200, max_history_chars)
        self.tool_payload_max_chars = max(80, tool_payload_max_chars)
        self.summarizer = summarizer

    def _has_oversized_tool_payload(self, history: Sequence[Dict[str, Any]]) -> bool:
        for idx, msg in enumerate(history):
            if msg.get("_pruned"):
                continue
            if _is_tool_message(msg):
                content = _content_to_str(msg.get("content"))
                is_last = idx == len(history) - 1
                if len(content) > self.tool_payload_max_chars and not is_last:
                    return True
                if len(content) > self.tool_payload_max_chars * 2:
                    return True
        return False

    def needs_compaction(
        self,
        context: Optional[Sequence[Dict[str, Any]]] = None,
        history: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> bool:
        ctx = list(context or [])
        hist = list(history or [])

        if len(ctx) > self.keep_recent_subtasks:
            return True
        if _chars_in_records(ctx, "response") > self.max_context_chars:
            return True
        if len(hist) > self.keep_recent_history:
            return True
        if _chars_in_records(hist, "content") > self.max_history_chars:
            return True
        if self._has_oversized_tool_payload(hist):
            return True
        return False

    async def _run_summarizer(
        self,
        older_subtasks: List[Dict[str, Any]],
        older_history: List[Dict[str, Any]],
        existing_summary: Optional[str],
    ) -> str:
        if self.summarizer is not None:
            try:
                res = self.summarizer(older_subtasks, older_history, existing_summary)
                if inspect.isawaitable(res):
                    res = await res
                text = _content_to_str(res).strip()
                if text:
                    if COMPACT_BLOCK_START not in text:
                        return _format_state_block([text])
                    return text
            except Exception as exc:
                print(f"[ContextCompactor] Custom summarizer failed, using deterministic fallback: {exc}")

        return _summarize_deterministic(
            older_subtasks=older_subtasks,
            older_history=older_history,
            existing_summary=existing_summary,
        )

    async def compact(
        self,
        context: Optional[Sequence[Dict[str, Any]]] = None,
        history: Optional[Sequence[Dict[str, Any]]] = None,
        existing_summary: Optional[str] = None,
    ) -> CompactionResult:
        """
        Summarize older completed subtasks and history into a compact system state block
        and prune stale intermediate tool payloads. Never mutates inputs.
        """
        ctx = [dict(item) for item in (context or [])]
        hist = [dict(item) for item in (history or [])]

        original_chars = _chars_in_records(ctx, "response") + _chars_in_records(hist, "content")
        existing_block = _format_state_block(_strip_block_markers(existing_summary))

        if not self.needs_compaction(ctx, hist):
            return CompactionResult(
                compacted=False,
                system_state_block=existing_block,
                retained_context=ctx,
                retained_history=hist,
                original_chars=original_chars,
                compacted_chars=original_chars,
                chars_saved=0,
            )

        # 1. Partition completed subtasks (context)
        older_subtasks: List[Dict[str, Any]] = []
        retained_context: List[Dict[str, Any]] = ctx

        if len(ctx) > self.keep_recent_subtasks:
            split_idx = len(ctx) - self.keep_recent_subtasks
            older_subtasks = ctx[:split_idx]
            retained_context = ctx[split_idx:]
        elif _chars_in_records(ctx, "response") > self.max_context_chars and len(ctx) > 1:
            older_subtasks = ctx[:-1]
            retained_context = ctx[-1:]

        # Cap any overly large response remaining in retained_context if still over budget
        for item in retained_context:
            resp = _content_to_str(item.get("response"))
            if len(resp) > self.max_context_chars:
                item["response"] = _truncate_head_tail(resp, self.max_context_chars)

        # 2. Partition history and prune stale intermediate tool payloads
        older_history: List[Dict[str, Any]] = []
        recent_history: List[Dict[str, Any]] = hist

        if len(hist) > self.keep_recent_history:
            split_idx = len(hist) - self.keep_recent_history
            older_history = hist[:split_idx]
            recent_history = hist[split_idx:]
        elif _chars_in_records(hist, "content") > self.max_history_chars and len(hist) > 2:
            split_idx = len(hist) - 2
            older_history = hist[:split_idx]
            recent_history = hist[split_idx:]

        pruned_tool_payloads = 0
        pruned_recent_history: List[Dict[str, Any]] = []
        for idx, msg in enumerate(recent_history):
            if _is_tool_message(msg) and not msg.get("_pruned"):
                is_last = idx == len(recent_history) - 1
                content_len = len(_content_to_str(msg.get("content")))
                if (not is_last and content_len > self.tool_payload_max_chars) or (
                    content_len > self.tool_payload_max_chars * 2
                ):
                    pruned_msg, was_pruned = _prune_tool_payload(msg, self.tool_payload_max_chars)
                    if was_pruned:
                        pruned_tool_payloads += 1
                    pruned_recent_history.append(pruned_msg)
                    continue
            pruned_recent_history.append(msg)

        for msg in older_history:
            if _is_tool_message(msg) and len(_content_to_str(msg.get("content"))) > self.tool_payload_max_chars:
                pruned_tool_payloads += 1

        # 3. Summarize older subtasks and older history into compact system state block
        if older_subtasks or older_history:
            system_state_block = await self._run_summarizer(
                older_subtasks=older_subtasks,
                older_history=older_history,
                existing_summary=existing_block,
            )
        else:
            system_state_block = existing_block

        compacted_chars = (
            len(system_state_block)
            + _chars_in_records(retained_context, "response")
            + _chars_in_records(pruned_recent_history, "content")
        )
        chars_saved = max(0, original_chars - compacted_chars)

        return CompactionResult(
            compacted=True,
            system_state_block=system_state_block,
            retained_context=retained_context,
            retained_history=pruned_recent_history,
            compacted_subtask_count=len(older_subtasks),
            pruned_history_count=len(older_history),
            pruned_tool_payloads=pruned_tool_payloads,
            original_chars=original_chars,
            compacted_chars=compacted_chars,
            chars_saved=chars_saved,
        )


def build_llm_summarizer(agent_name: str = "Coordinator") -> SummarizerFn:
    """
    Create an async summarizer backed by the configured agent LLM.
    Returns empty string if the LLM is unavailable so ContextCompactor falls back
    to deterministic extractive summarization.
    """

    async def _llm_summarize(
        older_subtasks: List[Dict[str, Any]],
        older_history: List[Dict[str, Any]],
        existing_summary: Optional[str],
    ) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage
        from backend.agents.model_providers.agent_llms import get_agent_llm

        model = get_agent_llm(agent_name)
        if model is None:
            return ""

        parts: List[str] = []
        if existing_summary:
            parts.append(f"EXISTING COMPACTED STATE:\n{existing_summary}")
        if older_subtasks:
            subtask_lines = []
            for item in older_subtasks:
                ag = item.get("agent_name") or item.get("agent") or "Agent"
                st = _content_to_str(item.get("subtask")).strip()
                resp = _truncate_head_tail(_content_to_str(item.get("response")).strip(), 800)
                subtask_lines.append(f"- [{ag}] ({st}) -> {resp}" if st else f"- [{ag}] {resp}")
            parts.append("COMPLETED SUBTASKS TO SUMMARIZE:\n" + "\n".join(subtask_lines))
        if older_history:
            hist_lines = []
            for msg in older_history:
                role = str(msg.get("role") or "unknown").upper()
                content = _truncate_head_tail(_content_to_str(msg.get("content")).strip(), 400)
                if content:
                    hist_lines.append(f"- {role}: {content}")
            if hist_lines:
                parts.append("OLDER CONVERSATION TURNS:\n" + "\n".join(hist_lines))

        if not parts:
            return ""

        messages = [
            SystemMessage(
                content=(
                    "You are a concise session state compactor. Merge the existing state, "
                    "completed subtasks, and older conversation turns into a compact bulleted "
                    "state block. Preserve key facts, file paths, commands, decisions, and outcomes. "
                    "Keep it brief and factual."
                )
            ),
            HumanMessage(content="\n\n".join(parts)),
        ]
        response = await model.ainvoke(messages)
        content = getattr(response, "content", response)
        if isinstance(content, list):
            content = "".join(
                str(p.get("text", p)) if isinstance(p, dict) else str(p) for p in content
            )
        return _content_to_str(content).strip()

    return _llm_summarize


def create_configured_compactor(
    llm_enabled: Optional[bool] = None,
    agent_name: Optional[str] = None,
) -> ContextCompactor:
    """
    Instantiate ContextCompactor using persisted UI settings (app_settings),
    falling back to deterministic mode if disabled or unconfigured.
    """
    enabled = llm_enabled
    chosen_agent = agent_name

    if enabled is None or chosen_agent is None:
        try:
            from backend.db.database import SessionLocal
            from backend.models.models import AppSetting

            db = SessionLocal()
            try:
                row = db.query(AppSetting).filter(AppSetting.key == "context_compaction").first()
                if row and isinstance(row.value, dict):
                    if enabled is None:
                        enabled = bool(row.value.get("llm_compaction_enabled", False))
                    if chosen_agent is None:
                        chosen_agent = str(row.value.get("agent_name") or "Coordinator")
            finally:
                db.close()
        except Exception:
            pass

    summarizer = build_llm_summarizer(chosen_agent or "Coordinator") if enabled else None
    return ContextCompactor(summarizer=summarizer)
