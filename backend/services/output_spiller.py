import asyncio
import contextvars
import inspect
import os
import re
import uuid
from typing import Any, Dict, List, Optional, Sequence

from langchain.tools import BaseTool
from langchain_core.runnables import RunnableConfig, ensure_config
from pydantic import BaseModel, Field

from backend.db.database import OPENAGENTS_DIR

DEFAULT_SPILL_THRESHOLD = int(os.environ.get("OPENAGENTS_SPILL_THRESHOLD", "2000"))
DEFAULT_HEAD_CHARS = 750
DEFAULT_TAIL_CHARS = 750
MAX_SLICE_CHARS = 1800

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def get_spills_dir() -> str:
    """Return the root directory for spilled tool outputs."""
    base_dir = os.path.expanduser(os.environ.get("OPENAGENTS_DIR", OPENAGENTS_DIR))
    return os.path.join(base_dir, "spills")


def _sanitize_segment(value: Optional[str], fallback: str) -> str:
    if not value:
        return fallback
    cleaned = _SAFE_NAME_RE.sub("_", str(value).strip()).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:100]


class SpillRecord(BaseModel):
    """Metadata for a single spilled tool output."""

    spill_id: str
    tool_name: str
    session_id: str
    spill_path: str
    original_chars: int
    original_lines: int
    preview_chars: int
    threshold: int


class SpillResult(BaseModel):
    """Outcome of checking/spilling a tool output."""

    spilled: bool
    content: str
    spill_path: Optional[str] = None
    spill_id: Optional[str] = None
    original_chars: int
    original_lines: int
    preview_chars: int
    record: Optional[SpillRecord] = None


class SpillContext(BaseModel):
    """Per-execution context tracking active session and spilled outputs."""

    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    step_index: Optional[int] = None
    agent_name: Optional[str] = None
    threshold: int = DEFAULT_SPILL_THRESHOLD
    spilled_records: List[SpillRecord] = Field(default_factory=list)


_spill_context_var: contextvars.ContextVar[Optional[SpillContext]] = contextvars.ContextVar(
    "openagents_spill_context",
    default=None,
)


def get_spill_context() -> Optional[SpillContext]:
    """Return the active SpillContext for the current async/thread context, if any."""
    return _spill_context_var.get()


def set_spill_context(
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: Optional[str] = None,
    threshold: Optional[int] = None,
) -> contextvars.Token:
    """Bind a SpillContext to the current contextvar scope."""
    ctx = SpillContext(
        session_id=session_id,
        turn_id=turn_id,
        step_index=step_index,
        agent_name=agent_name,
        threshold=threshold if threshold is not None else DEFAULT_SPILL_THRESHOLD,
    )
    return _spill_context_var.set(ctx)


def reset_spill_context(token: contextvars.Token) -> None:
    """Restore the previous SpillContext."""
    _spill_context_var.reset(token)


def build_spill_preview(
    output_str: str,
    spill_path: str,
    threshold: int,
    head_chars: int = DEFAULT_HEAD_CHARS,
    tail_chars: int = DEFAULT_TAIL_CHARS,
) -> str:
    """Format a compact head/tail preview with instructions to inspect the spill file."""
    total_chars = len(output_str)
    total_lines = output_str.count("\n") + (1 if output_str else 0)

    safe_head = max(0, head_chars)
    safe_tail = max(0, tail_chars)
    if safe_head + safe_tail >= total_chars:
        safe_head = total_chars // 2
        safe_tail = total_chars - safe_head

    head = output_str[:safe_head]
    tail = output_str[-safe_tail:] if safe_tail > 0 else ""
    omitted_chars = max(0, total_chars - len(head) - len(tail))

    parts = [
        f"[Tool output spilled: {total_chars} chars ({total_lines} lines) exceeded {threshold} char limit.]",
        f"Full output saved to: {spill_path}",
        f'Use `read_spill_slice(file_path="{spill_path}", start_line=1, end_line=100)` or shell slice commands to inspect specific sections.',
        "",
        f"--- HEAD ({len(head)} chars) ---",
        head,
    ]
    if omitted_chars > 0:
        parts.extend(["", f"... [{omitted_chars} chars omitted] ..."])
    if tail:
        parts.extend(["", f"--- TAIL ({len(tail)} chars) ---", tail])

    return "\n".join(parts)


def spill_output_if_needed(
    output: Any,
    tool_name: str,
    session_id: Optional[str] = None,
    threshold: Optional[int] = None,
    head_chars: int = DEFAULT_HEAD_CHARS,
    tail_chars: int = DEFAULT_TAIL_CHARS,
) -> SpillResult:
    """
    Persist oversized tool output to `.openagents/spills/<session_id>/<tool>_<id>.log`
    and return a compact head/tail preview + path.
    """
    output_str = "" if output is None else str(output)
    total_chars = len(output_str)
    total_lines = output_str.count("\n") + (1 if output_str else 0)

    ctx = get_spill_context()
    effective_threshold = (
        threshold
        if threshold is not None
        else (ctx.threshold if ctx is not None else DEFAULT_SPILL_THRESHOLD)
    )

    if total_chars <= effective_threshold:
        return SpillResult(
            spilled=False,
            content=output_str,
            original_chars=total_chars,
            original_lines=total_lines,
            preview_chars=total_chars,
        )

    effective_session = session_id or (ctx.session_id if ctx is not None else None) or "default"
    safe_session = _sanitize_segment(effective_session, "default")
    safe_tool = _sanitize_segment(tool_name, "tool")
    spill_id = uuid.uuid4().hex[:12]

    session_spill_dir = os.path.join(get_spills_dir(), safe_session)
    os.makedirs(session_spill_dir, exist_ok=True)
    spill_path = os.path.join(session_spill_dir, f"{safe_tool}_{spill_id}.log")

    with open(spill_path, "w", encoding="utf-8") as f:
        f.write(output_str)

    preview = build_spill_preview(
        output_str=output_str,
        spill_path=spill_path,
        threshold=effective_threshold,
        head_chars=head_chars,
        tail_chars=tail_chars,
    )

    record = SpillRecord(
        spill_id=spill_id,
        tool_name=tool_name,
        session_id=safe_session,
        spill_path=spill_path,
        original_chars=total_chars,
        original_lines=total_lines,
        preview_chars=len(preview),
        threshold=effective_threshold,
    )
    if ctx is not None:
        ctx.spilled_records.append(record)

    return SpillResult(
        spilled=True,
        content=preview,
        spill_path=spill_path,
        spill_id=spill_id,
        original_chars=total_chars,
        original_lines=total_lines,
        preview_chars=len(preview),
        record=record,
    )


class ReadSpillSliceSchema(BaseModel):
    file_path: str = Field(..., description="Absolute path to the spilled .log file.")
    start_line: int = Field(default=1, ge=1, description="1-based start line number (inclusive).")
    end_line: int = Field(default=100, ge=1, description="1-based end line number (inclusive).")
    max_chars: int = Field(
        default=MAX_SLICE_CHARS,
        ge=100,
        le=MAX_SLICE_CHARS,
        description="Maximum characters to return in this slice.",
    )


class ReadSpillSliceTool(BaseTool):
    """Tool allowing agents to inspect bounded line slices of spilled tool output files."""

    name: str = "read_spill_slice"
    description: str = (
        "Read a specific line range from a spilled tool output file under .openagents/spills/ "
        "without overflowing the prompt context."
    )
    args_schema: type[BaseModel] = ReadSpillSliceSchema

    def _run(
        self,
        file_path: str,
        start_line: int = 1,
        end_line: int = 100,
        max_chars: int = MAX_SLICE_CHARS,
    ) -> str:
        spills_root = os.path.realpath(get_spills_dir())
        target_path = os.path.realpath(os.path.expanduser(file_path))

        try:
            if os.path.commonpath([spills_root, target_path]) != spills_root:
                return f"❌ Access denied: path must be inside {spills_root}"
        except ValueError:
            return f"❌ Access denied: invalid path {file_path}"

        if not os.path.exists(target_path) or not os.path.isfile(target_path):
            return f"❌ Spill file not found: {file_path}"

        if end_line < start_line:
            end_line = start_line

        capped_max = min(max_chars, MAX_SLICE_CHARS)
        selected_lines: List[str] = []
        total_lines = 0
        truncated_by_chars = False
        char_count = 0

        with open(target_path, "r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f, start=1):
                total_lines = idx
                if idx < start_line or idx > end_line:
                    continue
                formatted = f"{idx}: {line.rstrip()}"
                next_len = char_count + len(formatted) + (1 if selected_lines else 0)
                if next_len > capped_max:
                    if not selected_lines:
                        selected_lines.append(formatted[:capped_max])
                    truncated_by_chars = True
                    break
                selected_lines.append(formatted)
                char_count = next_len

        if not selected_lines:
            return f"[No lines in range {start_line}-{end_line}; file has {total_lines} lines.]"

        header = f"[Spill slice {target_path} lines {start_line}-{min(end_line, start_line + len(selected_lines) - 1)} of {total_lines}]"
        if truncated_by_chars:
            header += " (truncated to max_chars; request a smaller line range to continue)"
        return header + "\n" + "\n".join(selected_lines)


class SpillingToolWrapper(BaseTool):
    """Wraps a LangChain BaseTool so oversized outputs are spilled to disk."""

    name: str
    description: str
    args_schema: Any = None
    inner_tool: BaseTool
    threshold: Optional[int] = None

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        raw_output = self.inner_tool._run(*args, **kwargs)
        result = spill_output_if_needed(
            output=raw_output,
            tool_name=self.name,
            threshold=self.threshold,
        )
        return result.content

    async def _arun(
        self,
        *args: Any,
        config: Optional[RunnableConfig] = None,
        **kwargs: Any,
    ) -> Any:
        has_custom_arun = type(self.inner_tool)._arun is not BaseTool._arun
        if has_custom_arun:
            sig = inspect.signature(self.inner_tool._arun)
            if "config" in sig.parameters:
                raw_output = await self.inner_tool._arun(*args, config=ensure_config(config), **kwargs)
            else:
                raw_output = await self.inner_tool._arun(*args, **kwargs)
        else:
            raw_output = await asyncio.to_thread(self.inner_tool._run, *args, **kwargs)
        result = spill_output_if_needed(
            output=raw_output,
            tool_name=self.name,
            threshold=self.threshold,
        )
        return result.content


def wrap_tool_with_spilling(
    tool: BaseTool,
    threshold: Optional[int] = None,
) -> BaseTool:
    """Wrap a single BaseTool with output spilling unless already wrapped or a slice reader."""
    if isinstance(tool, (SpillingToolWrapper, ReadSpillSliceTool)):
        return tool
    return SpillingToolWrapper(
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,
        inner_tool=tool,
        threshold=threshold,
    )


def wrap_tools_with_spilling(
    tools: Sequence[BaseTool],
    threshold: Optional[int] = None,
    include_slice_tool: bool = True,
) -> List[BaseTool]:
    """Wrap a sequence of tools with output spilling and optionally append ReadSpillSliceTool."""
    wrapped: List[BaseTool] = [
        wrap_tool_with_spilling(t, threshold=threshold) for t in tools
    ]
    if include_slice_tool and not any(t.name == "read_spill_slice" for t in wrapped):
        wrapped.append(ReadSpillSliceTool())
    return wrapped
