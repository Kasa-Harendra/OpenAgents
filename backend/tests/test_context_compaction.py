import os
import tempfile
import unittest.mock as mock

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="openagents_compact_test_")
os.environ["OPENAGENTS_DIR"] = _TMP_DIR
os.environ["OPENAGENTS_DB_PATH"] = os.path.join(_TMP_DIR, "test_compact.db")

from backend.db.database import Base, SessionLocal, engine  # noqa: E402
from backend.models.models import SessionEvent, SessionEventType  # noqa: E402
from backend.services import session_event_service  # noqa: E402
from backend.services.context_compactor import (  # noqa: E402
    COMPACT_BLOCK_END,
    COMPACT_BLOCK_START,
    ContextCompactor,
)
from backend.services.turn_engine import TurnEngine  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.mark.asyncio
async def test_compactor_noop_below_thresholds():
    compactor = ContextCompactor(
        keep_recent_subtasks=2,
        keep_recent_history=4,
        max_context_chars=2000,
        max_history_chars=2000,
    )
    ctx = [
        {"id": "1", "agent_name": "ResearchAgent", "response": "Short summary 1"},
        {"id": "2", "agent_name": "FileSystemAgent", "response": "Short summary 2"},
    ]
    hist = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there"},
    ]

    result = await compactor.compact(context=ctx, history=hist)
    assert result.compacted is False
    assert result.system_state_block == ""
    assert result.retained_context == ctx
    assert result.retained_history == hist
    assert result.chars_saved == 0


@pytest.mark.asyncio
async def test_compactor_summarizes_older_subtasks_and_rolls_forward():
    compactor = ContextCompactor(keep_recent_subtasks=1, max_context_chars=500)
    ctx = [
        {"id": "1", "agent_name": "ResearchAgent", "subtask": "Find specs", "response": "Spec A found " * 60},
        {"id": "2", "agent_name": "TerminalAgent", "subtask": "Run checks", "response": "All checks passed " * 60},
        {"id": "3", "agent_name": "FileSystemAgent", "subtask": "Write report", "response": "Wrote report.md"},
    ]

    res1 = await compactor.compact(context=ctx)
    assert res1.compacted is True
    assert res1.compacted_subtask_count == 2
    assert len(res1.retained_context) == 1
    assert res1.retained_context[0]["agent_name"] == "FileSystemAgent"
    assert COMPACT_BLOCK_START in res1.system_state_block
    assert COMPACT_BLOCK_END in res1.system_state_block
    assert "ResearchAgent" in res1.system_state_block
    assert "TerminalAgent" in res1.system_state_block
    assert res1.chars_saved > 0

    # Roll forward with a new subtask added
    ctx2 = res1.retained_context + [
        {"id": "4", "agent_name": "IntegratorAgent", "subtask": "Finalize", "response": "Finalized output"}
    ]
    res2 = await compactor.compact(context=ctx2, existing_summary=res1.system_state_block)
    assert res2.compacted is True
    assert "ResearchAgent" in res2.system_state_block
    assert "FileSystemAgent" in res2.system_state_block
    assert len(res2.retained_context) == 1
    assert res2.retained_context[0]["agent_name"] == "IntegratorAgent"


@pytest.mark.asyncio
async def test_compactor_prunes_stale_intermediate_tool_payloads():
    compactor = ContextCompactor(
        keep_recent_subtasks=2,
        keep_recent_history=4,
        tool_payload_max_chars=120,
    )
    large_tool_payload = "LOG_LINE " * 80
    hist = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "type": "tool_output", "agentName": "TerminalAgent", "content": large_tool_payload},
        {"role": "assistant", "content": "Turn 1 answer"},
        {"role": "user", "content": "Turn 2"},
        {"role": "assistant", "type": "tool_output", "agentName": "FileSystemAgent", "content": large_tool_payload},
        {"role": "assistant", "content": "Turn 2 answer"},
    ]

    res = await compactor.compact(context=[], history=hist)
    assert res.compacted is True
    assert res.pruned_history_count == 2
    assert res.pruned_tool_payloads == 2
    assert len(res.retained_history) == 4
    pruned_entry = res.retained_history[2]
    assert pruned_entry.get("_pruned") is True
    assert "[Pruned stale tool output from FileSystemAgent:" in pruned_entry["content"]
    assert "Prior Conversation:" in res.system_state_block


@pytest.mark.asyncio
async def test_compactor_custom_summarizer_and_fallback():
    async def failing_summarizer(older_subtasks, older_history, existing):
        raise RuntimeError("LLM unavailable")

    compactor = ContextCompactor(keep_recent_subtasks=1, summarizer=failing_summarizer)
    ctx = [
        {"id": "1", "agent_name": "ResearchAgent", "response": "Collected data"},
        {"id": "2", "agent_name": "FileSystemAgent", "response": "Saved data"},
    ]
    res = await compactor.compact(context=ctx)
    assert res.compacted is True
    assert "ResearchAgent" in res.system_state_block

    async def custom_summarizer(older_subtasks, older_history, existing):
        return f"Custom summary of {len(older_subtasks)} subtasks"

    compactor2 = ContextCompactor(keep_recent_subtasks=1, summarizer=custom_summarizer)
    res2 = await compactor2.compact(context=ctx)
    assert res2.compacted is True
    assert "Custom summary of 1 subtasks" in res2.system_state_block


class _FakeChunk:
    def __init__(self, content: str):
        self.content = content
        self.additional_kwargs = {}


class _CapturingAgent:
    name = "ResearchAgent"

    def __init__(self):
        self.seen_prompts = []

    async def astream_events(self, inputs, version="v2", config=None):
        msg = inputs["messages"][-1][1]
        self.seen_prompts.append(msg)
        yield {"event": "on_chat_model_stream", "data": {"chunk": _FakeChunk("Done!")}}


@pytest.mark.asyncio
async def test_turn_engine_records_compaction_event_and_injects_state():
    agent = _CapturingAgent()
    compactor = ContextCompactor(keep_recent_subtasks=1, max_context_chars=300)
    engine_inst = TurnEngine(
        session_id="sess-compact-1",
        turn_id="turn-compact-1",
        compactor=compactor,
    )
    ctx = [
        {"id": "1", "agent_name": "TerminalAgent", "response": "Output 1 " * 20},
        {"id": "2", "agent_name": "FileSystemAgent", "response": "Output 2 " * 20},
    ]

    ok, step_results = await engine_inst.run_agent_steps(
        agent=agent,
        prompt="Summarize findings",
        context=ctx,
        history=[],
    )
    assert ok is True
    assert len(step_results) == 1
    assert COMPACT_BLOCK_START in agent.seen_prompts[0]
    assert "TerminalAgent" in agent.seen_prompts[0]
    assert step_results[0].prompt_snapshot.prompt_sections.get("compacted") is True

    db = SessionLocal()
    try:
        events = session_event_service.get_events(db, "sess-compact-1")
        types = [e.event_type for e in events]
        assert SessionEventType.CONTEXT_COMPACTED.value in types
        state = session_event_service.reconstruct_session_state(db, "sess-compact-1")
        assert len(state["turns"]) == 1
        assert len(state["turns"][0]["compactions"]) == 1
        assert state["turns"][0]["compactions"][0]["compacted_subtask_count"] == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_agent_flow_process_subtask_and_chat_flow_compaction():
    import sys
    import types

    fake_agents_pkg = types.ModuleType("backend.agents")
    fake_mp_pkg = types.ModuleType("backend.agents.model_providers")
    fake_agent_llms = types.ModuleType("backend.agents.model_providers.agent_llms")
    fake_agent_llms.get_agent_llm = lambda name: None
    fake_prompts_pkg = types.ModuleType("backend.agents.prompts")
    fake_prompts = types.ModuleType("backend.agents.prompts.prompts")
    fake_prompts.get_agent_system_prompt = lambda name, default="": default

    stub_modules = {
        "backend.agents": fake_agents_pkg,
        "backend.agents.model_providers": fake_mp_pkg,
        "backend.agents.model_providers.agent_llms": fake_agent_llms,
        "backend.agents.prompts": fake_prompts_pkg,
        "backend.agents.prompts.prompts": fake_prompts,
    }

    with mock.patch.dict(sys.modules, stub_modules):
        from backend import agent_flow, chat_flow

        rendered = agent_flow._process_subtask(
            "Next step",
            [{"agent_name": "FileSystemAgent", "response": "Created foo.py"}],
            compacted_state="[COMPACTED SESSION STATE]\n- [ResearchAgent] Found API\n[/COMPACTED SESSION STATE]",
        )
        assert "[COMPACTED SESSION STATE]" in rendered
        assert "Created foo.py" in rendered
        assert "Next step" in rendered

        class _FakeModel:
            def __init__(self):
                self.seen_messages = []

            async def astream(self, messages):
                self.seen_messages = messages
                yield _FakeChunk("Compacted chat reply")

        fake_model = _FakeModel()
        long_history = [
            {"role": "user", "content": f"Message {i}"}
            if i % 2 == 0
            else {"role": "assistant", "type": "tool_output", "agentName": "TerminalAgent", "content": "X" * 600}
            for i in range(10)
        ]

        with mock.patch.object(chat_flow, "get_agent_llm", return_value=fake_model):
            out = await chat_flow.chat_node(
                {
                    "prompt": "What happened?",
                    "history": long_history,
                    "session_id": "sess-chat-compact",
                    "turn_id": "turn-chat-compact",
                    "messages": [],
                    "response": "",
                    "error": "",
                },
                config={"configurable": {}},
            )

        assert out["error"] == ""
        assert out["response"] == "Compacted chat reply"
        assert len(fake_model.seen_messages) >= 3
        assert COMPACT_BLOCK_START in fake_model.seen_messages[1].content


@pytest.mark.asyncio
async def test_compaction_settings_endpoints_and_llm_summarizer():
    import sys
    import types
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class _FakeSummaryLLM:
        async def ainvoke(self, messages):
            return _FakeChunk("- [ResearchAgent] LLM summarized state")

    fake_agents_pkg = types.ModuleType("backend.agents")
    fake_mp_pkg = types.ModuleType("backend.agents.model_providers")
    fake_agent_llms = types.ModuleType("backend.agents.model_providers.agent_llms")
    fake_agent_llms.get_agent_llm = lambda name: _FakeSummaryLLM() if name == "ResearchAgent" else None
    fake_agent_llms.load_agent_llms = lambda: None
    fake_prompts_pkg = types.ModuleType("backend.agents.prompts")
    fake_prompts = types.ModuleType("backend.agents.prompts.prompts")
    for _p_name in (
        "ORCHESTRATOR_PROMPT_BASE",
        "FILE_SYSTEM_PROMPT",
        "TERMINAL_PROMPT",
        "RESEARCH_PROMPT",
        "INTEGRATOR_AGENT_PROMPT",
        "RAG_PROMPT_BASE",
        "CODE_EXPLAINER_PROMPT_BASE",
        "YT_PROMPT_BASE",
    ):
        setattr(fake_prompts, _p_name, "")
    fake_prompts.get_agent_system_prompt = lambda name, default="": default
    fake_agent_flow = types.ModuleType("backend.agent_flow")
    fake_agent_flow.execute = lambda *a, **kw: None

    stub_modules = {
        "backend.agents": fake_agents_pkg,
        "backend.agents.model_providers": fake_mp_pkg,
        "backend.agents.model_providers.agent_llms": fake_agent_llms,
        "backend.agents.prompts": fake_prompts_pkg,
        "backend.agents.prompts.prompts": fake_prompts,
        "backend.agent_flow": fake_agent_flow,
    }

    with mock.patch.dict(sys.modules, stub_modules):
        from backend.db.database import get_db
        from backend.models.models import ContextCompactionSettings
        from backend.routers.agent_config import (
            read_compaction_settings,
            update_compaction_settings,
        )
        from backend.services.context_compactor import (
            build_llm_summarizer,
            create_configured_compactor,
        )

        app = FastAPI()
        app.add_api_route("/settings/compaction", read_compaction_settings, methods=["GET"], response_model=ContextCompactionSettings)
        app.add_api_route("/settings/compaction", update_compaction_settings, methods=["PUT"], response_model=ContextCompactionSettings)

        def override_get_db():
            s = SessionLocal()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        client = TestClient(app)

        # Default is disabled / Coordinator
        r0 = client.get("/settings/compaction")
        assert r0.status_code == 200
        assert r0.json() == {"llm_compaction_enabled": False, "agent_name": "Coordinator"}

        compactor_off = create_configured_compactor()
        assert compactor_off.summarizer is None

        # Enable via PUT
        r1 = client.put(
            "/settings/compaction",
            json={"llm_compaction_enabled": True, "agent_name": "ResearchAgent"},
        )
        assert r1.status_code == 200
        assert r1.json() == {"llm_compaction_enabled": True, "agent_name": "ResearchAgent"}

        r2 = client.get("/settings/compaction")
        assert r2.status_code == 200
        assert r2.json() == {"llm_compaction_enabled": True, "agent_name": "ResearchAgent"}

        compactor_on = create_configured_compactor()
        assert compactor_on.summarizer is not None

        summarizer = build_llm_summarizer("ResearchAgent")
        compactor_llm = create_configured_compactor(llm_enabled=True, agent_name="ResearchAgent")
        compactor_llm.keep_recent_subtasks = 1
        compactor_llm.summarizer = summarizer

        res = await compactor_llm.compact(
            context=[
                {"id": "1", "agent_name": "ResearchAgent", "response": "Long research findings"},
                {"id": "2", "agent_name": "FileSystemAgent", "response": "Saved"},
            ]
        )
        assert res.compacted is True
        assert "LLM summarized state" in res.system_state_block
