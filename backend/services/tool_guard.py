import asyncio
import contextvars
import inspect
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

from langchain.tools import BaseTool
from langchain_core.runnables import RunnableConfig, ensure_config
from pydantic import BaseModel

from backend.models.models import (
    PermissionPreset,
    SessionEventType,
    ToolGuardSettings,
    websocket_message,
)
from backend.services import session_event_service
from backend.services.harness_logger import get_harness_logger, preview_text, short_id

logger = get_harness_logger("openagents.tool_guard")

TOOL_GUARD_SETTINGS_KEY = "tool_guard"
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 300

# --- Tool Risk Classification ---
READ_ONLY_TOOLS: Set[str] = {
    "read_file",
    "list_directory",
    "search_files",
    "read_spill_slice",
    "ask_user_question",
    "IntermediateAnswer",
    "ddg_search",
    "web_search",
}

WORKSPACE_WRITE_TOOLS: Set[str] = {
    "write_file",
    "create_bulk",
    "create_directory",
    "copy_file",
    "move_bulk",
    "rename_bulk",
}

HIGH_RISK_TOOLS: Set[str] = {
    "run_windows_command",
    "run_linux_command",
    "run_macos_command",
    "delete_bulk",
    "delete_directory",
}

_SHELL_TOOLS: Set[str] = {
    "run_windows_command",
    "run_linux_command",
    "run_macos_command",
}

_DESTRUCTIVE_TOOL_NAME_RE = re.compile(
    r"(delete|remove|drop|destroy|exec|shell|run_command|kill|terminate|truncate|wipe|format|rm|del|purge)",
    re.IGNORECASE,
)

_READ_ONLY_MCP_NAME_RE = re.compile(
    r"^(get|list|read|search|fetch|find|query|describe|view|show|check|inspect)_",
    re.IGNORECASE,
)

_DESTRUCTIVE_CMD_RE = re.compile(
    r"(^|\s|;|&|\|)(rm\s|rm\b|del\s|rmdir\s|remove-item|mkfs|format\s|dd\s|shutdown|reboot|chmod\s+777|chown\s|kill\s+-9|taskkill)",
    re.IGNORECASE,
)


class AdmissionDecision(BaseModel):
    """Result of evaluating a tool call against the active permission policy."""

    action: str  # "allow" | "deny" | "require_approval"
    risk_level: str = "low"  # "low" | "medium" | "high"
    reason: str = ""


def _normalize_preset(preset: Optional[Any]) -> PermissionPreset:
    if isinstance(preset, PermissionPreset):
        return preset
    if isinstance(preset, str):
        try:
            return PermissionPreset(preset.strip().lower())
        except ValueError:
            pass
    return PermissionPreset.WORKSPACE_WRITE


def _format_tool_input_preview(tool_input: Any, max_chars: int = 1200) -> str:
    if tool_input is None:
        return ""
    if isinstance(tool_input, str):
        text = tool_input
    else:
        try:
            text = json.dumps(tool_input, default=str, ensure_ascii=False)
        except Exception:
            text = str(tool_input)
    if len(text) > max_chars:
        return text[:max_chars] + "... [truncated]"
    return text


def _extract_paths_from_input(tool_input: Any) -> List[str]:
    """Extract candidate file/directory paths from structured tool arguments."""
    paths: List[str] = []
    if not isinstance(tool_input, dict):
        return paths

    for key in ("path", "file_name", "src", "dst", "source", "destination", "target"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())

    for key in ("paths", "files"):
        val = tool_input.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    paths.append(item.strip())
                elif isinstance(item, dict):
                    for sub_key in ("path", "src", "dst", "old_path", "new_path"):
                        sub_val = item.get(sub_key)
                        if isinstance(sub_val, str) and sub_val.strip():
                            paths.append(sub_val.strip())
    return paths


def _is_within_workspace(candidate_path: str, base_directory: str) -> bool:
    try:
        base_real = os.path.realpath(os.path.expanduser(base_directory))
        cand_abs = candidate_path
        if not os.path.isabs(os.path.expanduser(candidate_path)):
            cand_abs = os.path.join(base_real, candidate_path)
        cand_real = os.path.realpath(os.path.expanduser(cand_abs))
        return os.path.commonpath([base_real, cand_real]) == base_real
    except ValueError:
        return False


def _has_destructive_shell_command(tool_input: Any) -> bool:
    commands: List[str] = []
    if isinstance(tool_input, dict):
        raw_cmds = tool_input.get("commands")
        if isinstance(raw_cmds, list):
            commands = [str(c) for c in raw_cmds]
        elif isinstance(raw_cmds, str):
            commands = [raw_cmds]
    elif isinstance(tool_input, str):
        commands = [tool_input]
    return any(bool(_DESTRUCTIVE_CMD_RE.search(cmd)) for cmd in commands)


def _classify_mcp_or_unknown_tool(tool_name: str) -> str:
    """Classify an MCP or custom tool into 'read', 'high_risk', or 'write'."""
    short_name = tool_name.split("__", 1)[1] if "__" in tool_name else tool_name
    if _DESTRUCTIVE_TOOL_NAME_RE.search(short_name):
        return "high_risk"
    if _READ_ONLY_MCP_NAME_RE.match(short_name):
        return "read"
    return "write"


def evaluate_tool_policy(
    tool_name: str,
    tool_input: Any = None,
    preset: Optional[Any] = None,
    base_directory: Optional[str] = None,
    session_allowlist: Optional[Set[str]] = None,
    require_approval_for_destructive_commands: bool = True,
) -> AdmissionDecision:
    """
    Evaluate whether a tool invocation should be allowed, denied, or require user approval.
    """
    effective_preset = _normalize_preset(preset)

    if effective_preset == PermissionPreset.DANGER_FULL_ACCESS:
        return AdmissionDecision(
            action="allow",
            risk_level="low",
            reason="Allowed by 'danger-full-access' preset.",
        )

    is_read_only_tool = tool_name in READ_ONLY_TOOLS
    is_workspace_write = tool_name in WORKSPACE_WRITE_TOOLS
    is_high_risk = tool_name in HIGH_RISK_TOOLS

    if not (is_read_only_tool or is_workspace_write or is_high_risk):
        category = _classify_mcp_or_unknown_tool(tool_name)
        if category == "read":
            is_read_only_tool = True
        elif category == "high_risk":
            is_high_risk = True
        else:
            is_workspace_write = True

    # Read-only preset: allow only read-only tools, deny everything else.
    if effective_preset == PermissionPreset.READ_ONLY:
        if is_read_only_tool:
            return AdmissionDecision(
                action="allow",
                risk_level="low",
                reason="Allowed read-only tool under 'read-only' preset.",
            )
        return AdmissionDecision(
            action="deny",
            risk_level="high" if is_high_risk else "medium",
            reason=f"Tool '{tool_name}' is blocked by the 'read-only' permission preset.",
        )

    # Workspace-write preset:
    if is_read_only_tool:
        return AdmissionDecision(
            action="allow",
            risk_level="low",
            reason="Read-only tool allowed.",
        )

    if session_allowlist and tool_name in session_allowlist:
        return AdmissionDecision(
            action="allow",
            risk_level="medium",
            reason=f"Tool '{tool_name}' pre-approved for this session.",
        )

    if is_high_risk:
        if tool_name in _SHELL_TOOLS:
            destructive = _has_destructive_shell_command(tool_input)
            if destructive and require_approval_for_destructive_commands:
                return AdmissionDecision(
                    action="require_approval",
                    risk_level="high",
                    reason=f"Shell command in '{tool_name}' contains potentially destructive operations and requires approval.",
                )
            return AdmissionDecision(
                action="require_approval",
                risk_level="high",
                reason=f"Shell execution tool '{tool_name}' requires user approval under 'workspace-write' preset.",
            )
        return AdmissionDecision(
            action="require_approval",
            risk_level="high",
            reason=f"Destructive or high-risk tool '{tool_name}' requires user approval.",
        )

    # Workspace-write tool: check workspace boundary if base_directory is provided.
    if base_directory:
        candidate_paths = _extract_paths_from_input(tool_input)
        outside = [p for p in candidate_paths if not _is_within_workspace(p, base_directory)]
        if outside:
            return AdmissionDecision(
                action="require_approval",
                risk_level="high",
                reason=f"Tool '{tool_name}' targets path(s) outside the workspace ({', '.join(outside[:3])}) and requires approval.",
            )

    # Non-built-in / MCP write tools require approval in workspace-write mode.
    if tool_name not in WORKSPACE_WRITE_TOOLS:
        return AdmissionDecision(
            action="require_approval",
            risk_level="medium",
            reason=f"External/MCP tool '{tool_name}' requires user approval.",
        )

    return AdmissionDecision(
        action="allow",
        risk_level="low",
        reason="Workspace write tool allowed within workspace.",
    )


@dataclass
class PendingApproval:
    """In-flight tool approval request waiting on an asyncio.Event."""

    approval_id: str
    session_id: Optional[str]
    tool_name: str
    tool_input: str
    agent_name: str
    risk_level: str
    reason: str
    preset: str
    event: asyncio.Event = field(default_factory=asyncio.Event)
    approved: Optional[bool] = None
    decision_reason: Optional[str] = None
    remember_for_session: bool = False


class ToolGuardManager:
    """Coordinates interactive tool approvals via asyncio.Event and session allowlists."""

    def __init__(self) -> None:
        self._pending: Dict[str, PendingApproval] = {}
        self._session_allowlists: Dict[str, Set[str]] = {}

    def get_session_allowlist(self, session_id: Optional[str]) -> Set[str]:
        if not session_id:
            return set()
        return self._session_allowlists.get(session_id, set())

    def get_pending(self, approval_id: str) -> Optional[PendingApproval]:
        return self._pending.get(approval_id)

    def get_pending_for_session(self, session_id: str) -> List[PendingApproval]:
        return [p for p in self._pending.values() if p.session_id == session_id]

    async def request_approval(
        self,
        *,
        session_id: Optional[str],
        agent_name: str,
        tool_name: str,
        tool_input: Any,
        risk_level: str,
        reason: str,
        preset: str,
        step_index: Optional[int] = None,
        callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None,
        timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    ) -> Tuple[bool, Optional[str]]:
        if callback is None:
            return False, "No interactive UI callback available to approve high-risk tool."

        approval_id = str(uuid.uuid4())
        input_preview = _format_tool_input_preview(tool_input)
        pending = PendingApproval(
            approval_id=approval_id,
            session_id=session_id,
            tool_name=tool_name,
            tool_input=input_preview,
            agent_name=agent_name,
            risk_level=risk_level,
            reason=reason,
            preset=preset,
        )
        self._pending[approval_id] = pending
        logger.warning(
            "[session=%s step=%s] GUARD PAUSE   | approval_id=%s | agent=%s | tool=%s | risk=%s | waiting for user approval (%s)",
            short_id(session_id),
            step_index if step_index is not None else "-",
            short_id(approval_id),
            agent_name,
            tool_name,
            risk_level,
            preview_text(reason, 100),
        )

        try:
            await callback(
                websocket_message(
                    type="approval_required",
                    session_id=session_id,
                    agent_name=agent_name,
                    step=step_index,
                    content={
                        "approval_id": approval_id,
                        "tool_name": tool_name,
                        "tool_input": input_preview,
                        "risk_level": risk_level,
                        "reason": reason,
                        "preset": preset,
                    },
                )
            )

            try:
                await asyncio.wait_for(pending.event.wait(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                logger.warning(
                    "[session=%s] GUARD TIMEOUT | approval_id=%s | tool=%s | timed out after %ss",
                    short_id(session_id),
                    short_id(approval_id),
                    tool_name,
                    timeout_seconds,
                )
                return False, f"Approval timed out after {timeout_seconds}s."

            approved = bool(pending.approved)
            if approved and pending.remember_for_session and session_id:
                self._session_allowlists.setdefault(session_id, set()).add(tool_name)

            return approved, pending.decision_reason
        finally:
            self._pending.pop(approval_id, None)

    def resolve_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        reason: Optional[str] = None,
        remember_for_session: bool = False,
    ) -> bool:
        pending = self._pending.get(approval_id)
        if pending is None:
            return False
        pending.approved = approved
        pending.decision_reason = reason or (
            "Approved by user." if approved else "Denied by user."
        )
        pending.remember_for_session = remember_for_session
        pending.event.set()
        logger.info(
            "[session=%s] GUARD RESUME  | approval_id=%s | tool=%s | approved=%s | remember=%s | reason=%s",
            short_id(pending.session_id),
            short_id(approval_id),
            pending.tool_name,
            approved,
            remember_for_session,
            pending.decision_reason,
        )
        return True

    def cancel_session_approvals(self, session_id: Optional[str]) -> int:
        if not session_id:
            return 0
        count = 0
        for pending in list(self._pending.values()):
            if pending.session_id == session_id:
                pending.approved = False
                pending.decision_reason = "Execution cancelled by user."
                pending.event.set()
                count += 1
        return count

    def clear_session(self, session_id: Optional[str]) -> None:
        self.cancel_session_approvals(session_id)
        if session_id:
            self._session_allowlists.pop(session_id, None)


tool_guard_manager = ToolGuardManager()


@dataclass
class ToolGuardContext:
    """Per-execution context for programmatic tool admission."""

    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    step_index: Optional[int] = None
    agent_name: str = "Agent"
    preset: PermissionPreset = PermissionPreset.WORKSPACE_WRITE
    base_directory: Optional[str] = None
    callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None
    manager: ToolGuardManager = field(default_factory=lambda: tool_guard_manager)
    timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    require_approval_for_destructive_commands: bool = True
    loop: Optional[asyncio.AbstractEventLoop] = None
    admitted_calls: List[Dict[str, Any]] = field(default_factory=list)


_tool_guard_context_var: contextvars.ContextVar[Optional[ToolGuardContext]] = (
    contextvars.ContextVar("openagents_tool_guard_context", default=None)
)


def get_tool_guard_context() -> Optional[ToolGuardContext]:
    return _tool_guard_context_var.get()


def set_tool_guard_context(
    *,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    step_index: Optional[int] = None,
    agent_name: str = "Agent",
    preset: Optional[Any] = None,
    base_directory: Optional[str] = None,
    callback: Optional[Callable[[websocket_message], Awaitable[Any]]] = None,
    manager: Optional[ToolGuardManager] = None,
    timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    require_approval_for_destructive_commands: bool = True,
) -> contextvars.Token:
    try:
        running_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    ctx = ToolGuardContext(
        session_id=session_id,
        turn_id=turn_id,
        step_index=step_index,
        agent_name=agent_name,
        preset=_normalize_preset(preset),
        base_directory=base_directory,
        callback=callback,
        manager=manager or tool_guard_manager,
        timeout_seconds=timeout_seconds,
        require_approval_for_destructive_commands=require_approval_for_destructive_commands,
        loop=running_loop,
    )
    return _tool_guard_context_var.set(ctx)


def reset_tool_guard_context(token: contextvars.Token) -> None:
    _tool_guard_context_var.reset(token)


def load_tool_guard_settings() -> ToolGuardSettings:
    """Load persisted ToolGuardSettings from SQLite, returning defaults on error."""
    try:
        from backend.db.database import SessionLocal
        from backend.models.models import AppSetting

        db = SessionLocal()
        try:
            row = (
                db.query(AppSetting)
                .filter(AppSetting.key == TOOL_GUARD_SETTINGS_KEY)
                .first()
            )
            if not row or not isinstance(row.value, dict):
                return ToolGuardSettings()
            return ToolGuardSettings(**row.value)
        finally:
            db.close()
    except Exception:
        return ToolGuardSettings()


async def authorize_tool_call(
    tool_name: str,
    tool_input: Any,
    ctx: Optional[ToolGuardContext] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Run the two-phase admission check before a tool's body executes.
    Records tool/admission_requested and tool/approved or tool/rejected.
    """
    active_ctx = ctx or get_tool_guard_context()
    if active_ctx is None:
        return True, None

    input_preview = _format_tool_input_preview(tool_input, max_chars=1000)

    await session_event_service.record_event_async(
        session_id=active_ctx.session_id,
        turn_id=active_ctx.turn_id,
        step_index=active_ctx.step_index,
        event_type=SessionEventType.TOOL_ADMISSION_REQUESTED,
        agent_name=active_ctx.agent_name,
        payload={
            "tool_name": tool_name,
            "input": input_preview,
            "preset": active_ctx.preset.value,
        },
    )

    decision = evaluate_tool_policy(
        tool_name=tool_name,
        tool_input=tool_input,
        preset=active_ctx.preset,
        base_directory=active_ctx.base_directory,
        session_allowlist=active_ctx.manager.get_session_allowlist(active_ctx.session_id),
        require_approval_for_destructive_commands=active_ctx.require_approval_for_destructive_commands,
    )
    logger.info(
        "[session=%s step=%s] GUARD CHECK   | agent=%s | tool=%s | preset=%s | decision=%s (%s) | %s",
        short_id(active_ctx.session_id),
        active_ctx.step_index if active_ctx.step_index is not None else "-",
        active_ctx.agent_name,
        tool_name,
        active_ctx.preset.value,
        decision.action,
        decision.risk_level,
        preview_text(decision.reason, 100),
    )

    allowed = False
    reason: Optional[str] = decision.reason

    if decision.action == "allow":
        allowed = True
    elif decision.action == "deny":
        allowed = False
    elif decision.action == "require_approval":
        allowed, approval_reason = await active_ctx.manager.request_approval(
            session_id=active_ctx.session_id,
            agent_name=active_ctx.agent_name,
            tool_name=tool_name,
            tool_input=tool_input,
            risk_level=decision.risk_level,
            reason=decision.reason,
            preset=active_ctx.preset.value,
            step_index=active_ctx.step_index,
            callback=active_ctx.callback,
            timeout_seconds=active_ctx.timeout_seconds,
        )
        if approval_reason:
            reason = approval_reason

    if allowed:
        await session_event_service.record_event_async(
            session_id=active_ctx.session_id,
            turn_id=active_ctx.turn_id,
            step_index=active_ctx.step_index,
            event_type=SessionEventType.TOOL_APPROVED,
            agent_name=active_ctx.agent_name,
            payload={"tool_name": tool_name, "reason": reason},
        )
    else:
        logger.warning(
            "[session=%s step=%s] GUARD BLOCKED | agent=%s | tool=%s | reason=%s",
            short_id(active_ctx.session_id),
            active_ctx.step_index if active_ctx.step_index is not None else "-",
            active_ctx.agent_name,
            tool_name,
            reason or "Rejected by ToolGuard",
        )
        await session_event_service.record_event_async(
            session_id=active_ctx.session_id,
            turn_id=active_ctx.turn_id,
            step_index=active_ctx.step_index,
            event_type=SessionEventType.TOOL_REJECTED,
            agent_name=active_ctx.agent_name,
            payload={"tool_name": tool_name, "reason": reason or "Rejected by ToolGuard"},
        )

    active_ctx.admitted_calls.append(
        {"tool_name": tool_name, "allowed": allowed, "reason": reason}
    )
    return allowed, reason


def _authorize_sync_fallback(
    tool_name: str,
    tool_input: Any,
    ctx: Optional[ToolGuardContext],
) -> Tuple[bool, Optional[str]]:
    if ctx is None:
        return True, None
    if ctx.loop is not None and ctx.loop.is_running():
        future = asyncio.run_coroutine_threadsafe(
            authorize_tool_call(tool_name, tool_input, ctx), ctx.loop
        )
        return future.result(timeout=ctx.timeout_seconds + 5)

    decision = evaluate_tool_policy(
        tool_name=tool_name,
        tool_input=tool_input,
        preset=ctx.preset,
        base_directory=ctx.base_directory,
        session_allowlist=ctx.manager.get_session_allowlist(ctx.session_id),
        require_approval_for_destructive_commands=ctx.require_approval_for_destructive_commands,
    )
    if decision.action == "allow":
        return True, decision.reason
    return False, decision.reason or "Tool requires interactive async approval."


class GuardedToolWrapper(BaseTool):
    """Wraps a LangChain BaseTool to enforce ToolGuard admission before execution."""

    name: str
    description: str
    args_schema: Any = None
    inner_tool: BaseTool

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        ctx = get_tool_guard_context()
        tool_input = kwargs if kwargs else (args[0] if len(args) == 1 else list(args))
        allowed, reason = _authorize_sync_fallback(self.name, tool_input, ctx)
        if not allowed:
            return f"❌ Tool '{self.name}' execution blocked: {reason}"
        return self.inner_tool._run(*args, **kwargs)

    async def _arun(
        self,
        *args: Any,
        config: Optional[RunnableConfig] = None,
        **kwargs: Any,
    ) -> Any:
        ctx = get_tool_guard_context()
        tool_input = kwargs if kwargs else (args[0] if len(args) == 1 else list(args))
        allowed, reason = await authorize_tool_call(self.name, tool_input, ctx)
        if not allowed:
            return f"❌ Tool '{self.name}' execution blocked: {reason}"

        has_custom_arun = type(self.inner_tool)._arun is not BaseTool._arun
        if has_custom_arun:
            sig = inspect.signature(self.inner_tool._arun)
            if "config" in sig.parameters:
                return await self.inner_tool._arun(*args, config=ensure_config(config), **kwargs)
            return await self.inner_tool._arun(*args, **kwargs)
        return await asyncio.to_thread(self.inner_tool._run, *args, **kwargs)


def wrap_tool_with_guard(tool: BaseTool) -> BaseTool:
    """Wrap a single BaseTool with ToolGuard admission unless already wrapped."""
    if isinstance(tool, GuardedToolWrapper):
        return tool
    return GuardedToolWrapper(
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,
        inner_tool=tool,
    )


def wrap_tools_with_guard(tools: Sequence[BaseTool]) -> List[BaseTool]:
    """Wrap a sequence of tools with ToolGuard admission."""
    return [wrap_tool_with_guard(t) for t in tools]
