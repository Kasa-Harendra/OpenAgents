import asyncio
import os
import tempfile
import unittest
from typing import Any, List

from fastapi.testclient import TestClient
from langchain.tools import BaseTool
from pydantic import BaseModel, Field

_TMP_DIR = tempfile.mkdtemp(prefix="openagents_toolguard_test_")
os.environ["OPENAGENTS_DIR"] = _TMP_DIR
os.environ["OPENAGENTS_DB_PATH"] = os.path.join(_TMP_DIR, "test_toolguard.db")

from backend.db.database import Base, SessionLocal, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.models.models import (  # noqa: E402
    PermissionPreset,
    SessionEvent,
    SessionEventType,
    websocket_message,
)
from backend.services.tool_guard import (  # noqa: E402
    ToolGuardManager,
    evaluate_tool_policy,
    reset_tool_guard_context,
    set_tool_guard_context,
    wrap_tool_with_guard,
)


class _DummyArgs(BaseModel):
    commands: List[str] = Field(default_factory=list)


class _DummyHighRiskTool(BaseTool):
    name: str = "run_windows_command"
    description: str = "Dummy high-risk command tool"
    args_schema: type[BaseModel] = _DummyArgs
    executed_count: int = 0

    def _run(self, commands: List[str]) -> str:
        self.executed_count += 1
        return f"executed:{','.join(commands)}"


class _DummyWriteArgs(BaseModel):
    path: str
    content: str = ""


class _DummyWriteTool(BaseTool):
    name: str = "write_file"
    description: str = "Dummy workspace write tool"
    args_schema: type[BaseModel] = _DummyWriteArgs
    executed_count: int = 0

    def _run(self, path: str, content: str = "") -> str:
        self.executed_count += 1
        return f"wrote:{path}"


class TestToolGuardPolicy(unittest.TestCase):
    def test_read_only_preset(self):
        self.assertEqual(
            evaluate_tool_policy("read_file", {"path": "a.txt"}, PermissionPreset.READ_ONLY).action,
            "allow",
        )
        self.assertEqual(
            evaluate_tool_policy("github__list_issues", {}, PermissionPreset.READ_ONLY).action,
            "allow",
        )
        self.assertEqual(
            evaluate_tool_policy("write_file", {"path": "a.txt"}, PermissionPreset.READ_ONLY).action,
            "deny",
        )
        self.assertEqual(
            evaluate_tool_policy("run_windows_command", {"commands": ["dir"]}, PermissionPreset.READ_ONLY).action,
            "deny",
        )

    def test_workspace_write_preset(self):
        ws_dir = os.path.join(_TMP_DIR, "workspace")
        os.makedirs(ws_dir, exist_ok=True)
        inside = os.path.join(ws_dir, "notes.md")
        outside = os.path.join(_TMP_DIR, "outside.md")

        self.assertEqual(
            evaluate_tool_policy(
                "write_file",
                {"path": inside},
                PermissionPreset.WORKSPACE_WRITE,
                base_directory=ws_dir,
            ).action,
            "allow",
        )
        self.assertEqual(
            evaluate_tool_policy(
                "write_file",
                {"path": outside},
                PermissionPreset.WORKSPACE_WRITE,
                base_directory=ws_dir,
            ).action,
            "require_approval",
        )
        self.assertEqual(
            evaluate_tool_policy(
                "delete_bulk",
                {"paths": [inside]},
                PermissionPreset.WORKSPACE_WRITE,
                base_directory=ws_dir,
            ).action,
            "require_approval",
        )
        cmd_decision = evaluate_tool_policy(
            "run_macos_command",
            {"commands": ["rm -rf /tmp/foo"]},
            PermissionPreset.WORKSPACE_WRITE,
            base_directory=ws_dir,
        )
        self.assertEqual(cmd_decision.action, "require_approval")
        self.assertEqual(cmd_decision.risk_level, "high")

        self.assertEqual(
            evaluate_tool_policy(
                "github__delete_repository",
                {"repo": "x"},
                PermissionPreset.WORKSPACE_WRITE,
            ).action,
            "require_approval",
        )
        self.assertEqual(
            evaluate_tool_policy(
                "github__get_issue",
                {"id": 1},
                PermissionPreset.WORKSPACE_WRITE,
            ).action,
            "allow",
        )

    def test_danger_full_access_preset(self):
        for tool_name in ("run_windows_command", "delete_bulk", "github__delete_repository"):
            self.assertEqual(
                evaluate_tool_policy(tool_name, {}, PermissionPreset.DANGER_FULL_ACCESS).action,
                "allow",
            )


class TestToolGuardExecution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    def tearDown(self):
        Base.metadata.drop_all(bind=engine)

    async def test_pause_and_approve_flow(self):
        manager = ToolGuardManager()
        inner = _DummyHighRiskTool()
        guarded = wrap_tool_with_guard(inner)
        emitted: List[websocket_message] = []

        async def ws_callback(msg: websocket_message):
            emitted.append(msg)

        token = set_tool_guard_context(
            session_id="sess-approve",
            turn_id="turn-1",
            step_index=1,
            agent_name="TerminalAgent",
            preset=PermissionPreset.WORKSPACE_WRITE,
            callback=ws_callback,
            manager=manager,
        )
        try:
            task = asyncio.create_task(guarded._arun(commands=["echo hi"]))
            await asyncio.sleep(0.05)

            # Inner tool must NOT have executed while waiting for approval
            self.assertEqual(inner.executed_count, 0)
            approval_msgs = [m for m in emitted if m.type == "approval_required"]
            self.assertEqual(len(approval_msgs), 1)
            approval_id = approval_msgs[0].content["approval_id"]
            self.assertEqual(approval_msgs[0].content["tool_name"], "run_windows_command")

            resolved = manager.resolve_approval(
                approval_id, approved=True, remember_for_session=True
            )
            self.assertTrue(resolved)

            result = await task
            self.assertEqual(result, "executed:echo hi")
            self.assertEqual(inner.executed_count, 1)

            # Second call in same session should be auto-allowed via session allowlist
            result2 = await guarded._arun(commands=["echo again"])
            self.assertEqual(result2, "executed:echo again")
            self.assertEqual(inner.executed_count, 2)
            self.assertEqual(len([m for m in emitted if m.type == "approval_required"]), 1)
        finally:
            reset_tool_guard_context(token)

        db = SessionLocal()
        try:
            events = (
                db.query(SessionEvent)
                .filter(SessionEvent.session_id == "sess-approve")
                .order_by(SessionEvent.seq.asc())
                .all()
            )
            types = [e.event_type for e in events]
            self.assertIn(SessionEventType.TOOL_ADMISSION_REQUESTED.value, types)
            self.assertIn(SessionEventType.TOOL_APPROVED.value, types)
        finally:
            db.close()

    async def test_pause_and_deny_flow(self):
        manager = ToolGuardManager()
        inner = _DummyHighRiskTool()
        guarded = wrap_tool_with_guard(inner)
        emitted: List[websocket_message] = []

        async def ws_callback(msg: websocket_message):
            emitted.append(msg)

        token = set_tool_guard_context(
            session_id="sess-deny",
            turn_id="turn-2",
            step_index=1,
            agent_name="TerminalAgent",
            preset=PermissionPreset.WORKSPACE_WRITE,
            callback=ws_callback,
            manager=manager,
        )
        try:
            task = asyncio.create_task(guarded._arun(commands=["del /f secret.txt"]))
            await asyncio.sleep(0.05)

            self.assertEqual(inner.executed_count, 0)
            approval_id = emitted[0].content["approval_id"]
            manager.resolve_approval(approval_id, approved=False, reason="User rejected")

            result = await task
            self.assertIn("execution blocked", result)
            self.assertIn("User rejected", result)
            self.assertEqual(inner.executed_count, 0)
        finally:
            reset_tool_guard_context(token)

        db = SessionLocal()
        try:
            events = (
                db.query(SessionEvent)
                .filter(SessionEvent.session_id == "sess-deny")
                .order_by(SessionEvent.seq.asc())
                .all()
            )
            types = [e.event_type for e in events]
            self.assertIn(SessionEventType.TOOL_ADMISSION_REQUESTED.value, types)
            self.assertIn(SessionEventType.TOOL_REJECTED.value, types)
        finally:
            db.close()

    async def test_cancel_session_unblocks_pending_approval(self):
        manager = ToolGuardManager()
        inner = _DummyHighRiskTool()
        guarded = wrap_tool_with_guard(inner)

        async def ws_callback(msg: websocket_message):
            pass

        token = set_tool_guard_context(
            session_id="sess-cancel",
            turn_id="turn-3",
            step_index=1,
            agent_name="TerminalAgent",
            preset=PermissionPreset.WORKSPACE_WRITE,
            callback=ws_callback,
            manager=manager,
        )
        try:
            task = asyncio.create_task(guarded._arun(commands=["ls"]))
            await asyncio.sleep(0.05)
            cancelled = manager.cancel_session_approvals("sess-cancel")
            self.assertEqual(cancelled, 1)
            result = await task
            self.assertIn("execution blocked", result)
            self.assertEqual(inner.executed_count, 0)
        finally:
            reset_tool_guard_context(token)


class TestToolGuardSettingsAPI(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.client = TestClient(app)

    def tearDown(self):
        Base.metadata.drop_all(bind=engine)

    def test_get_and_put_tool_guard_settings(self):
        res = self.client.get("/settings/tool-guard")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["preset"], "workspace-write")

        put_res = self.client.put(
            "/settings/tool-guard",
            json={
                "preset": "read-only",
                "approval_timeout_seconds": 120,
                "require_approval_for_destructive_commands": True,
            },
        )
        self.assertEqual(put_res.status_code, 200)
        self.assertEqual(put_res.json()["preset"], "read-only")
        self.assertEqual(put_res.json()["approval_timeout_seconds"], 120)

        res2 = self.client.get("/settings/tool-guard")
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["preset"], "read-only")


if __name__ == "__main__":
    unittest.main()
