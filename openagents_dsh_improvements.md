# OpenAgents Architecture & Harness Improvements Roadmap

> [!NOTE]
> This document outlines the architectural improvements adapted from **DeepSeek Harness (`dsh`)** for **OpenAgents** (FastAPI + LangChain/LangGraph + React/Electron), preserving OpenAgents' multi-agent workflow while adding DSH-grade reliability, safety, extensibility, and human-in-the-loop interactivity.

---

## High-Level Target Architecture

```mermaid
flowchart TD
    UI["Electron / React UI (ChatWindow, SettingsPage)"]
    WS["FastAPI WebSocket & REST Layer (main.py)"]
    
    subgraph Core["Turn & Step Harness Engine"]
        TE["TurnEngine (turn/start -> step -> turn/end)"]
        SE["SessionEvent Append-Only Log (SQLite)"]
        TG["ToolGuard (Permission Tiers & Approvals)"]
        IM["InteractionManager (ask_user_question)"]
        SP["Output Spiller & Context Compactor"]
    end

    subgraph Ext["Unified Extension Registry"]
        CA["UI CustomAgents (SQLite)"]
        PL["Folder Plugins (~/.openagents/plugins/)"]
        MCP["MCPSessionPool (stdio / sse / OAuth)"]
        SK["Skills (SKILL.md)"]
    end

    ORCH["OrchestratorAgent (Dynamic Task DAG)"]

    UI <-->|"WebSocket + QuestionPanel"| WS
    WS <--> TE
    TE --> SE
    TE --> TG
    TE --> IM
    TE --> SP
    TE <--> ORCH
    ORCH <--> Ext
    Ext -->|"StructuredTools & Hooks"| TE
```

---

## 1. Core Execution & Reliability Engine

### 1.1 Append-Only `SessionEvent` Log (Event Sourcing)
- **Current Gap**: Execution context in [agent_flow.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agent_flow.py) relies on ephemeral in-memory lists and string concatenation (`_process_subtask`), while [main.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/main.py) only persists final `agent_response`, `tool_output`, and `error` messages.
- **Improvement**: Introduce an immutable, append-only `SessionEvent` table in SQLite covering:
  - `turn/start`, `turn/end`
  - `step/start`, `step/end`
  - `thought/chunk`, `message/chunk`
  - `tool/admission_requested`, `tool/approved`, `tool/rejected`, `tool/execution_start`, `tool/execution_end`, `tool/spilled`
  - `user_question/asked`, `user_question/answered`
  - `subagent/spawned`, `subagent/completed`
- **Benefit**: Enables crash recovery, exact session replay/resume, audit logs, and consistent WebSocket streaming.

### 1.2 Explicit Turn & Step Lifecycle (`TurnEngine`)
- **Current Gap**: `_invoke_agent` in [agent_flow.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agent_flow.py#L77-L161) wraps `astream_events` in a coarse `MAX_RETRIES = 3` loop.
- **Improvement**: Separate execution into formal **Turns** (one user request) and **Steps** (one LLM call + tool calls + validation). Each step snapshots prompt sections, streams typed events, runs tool admission guards, and evaluates whether another step is needed.

### 1.3 Tool Output Spilling
- **Current Gap**: Large tool outputs (e.g., long terminal logs or large file reads) are fed directly into the prompt context, risking token overflow and degraded reasoning.
- **Improvement**: Intercept tool outputs exceeding a threshold (e.g., `2,000` characters), write the full output to `.openagents/spills/<session_id>/<tool>_<id>.log`, and return a head/tail preview plus the file path so the agent can inspect slices on demand.

### 1.4 Context Compaction
- **Current Gap**: Long multi-step sessions accumulate raw message history without pruning.
- **Improvement**: Periodically summarize completed subtasks into a compact system state block and prune stale intermediate tool payloads before assembling the next step's prompt.

---

## 2. Safety, Permissions & Human-in-the-Loop (HITL)

### 2.1 Two-Phase Guarded Tool Pipeline (`ToolGuard`)
- **Current Gap**: Safety relies primarily on system prompt instructions (e.g., instructing `TerminalAgent` not to run `rm` or `del`).
- **Improvement**: Enforce programmatic **Tool Admission** before **Tool Execution**:
  - Permission presets: `read-only`, `workspace-write`, and `danger-full-access`.
  - High-risk tools (`run_windows_command`, `delete_bulk`, destructive MCP tools) pause execution via an `asyncio.Event`, emit an `approval_required` WebSocket event to the UI, and wait for user approval or denial before running.

### 2.2 Interactive Clarification (`ask_user_question`)
- **Current Gap**: Agents cannot pause mid-execution to ask the user for clarification when a request is ambiguous (e.g., choosing among multiple available Wi-Fi networks, branches, or files).
- **Improvement**:
  - **Backend (`InteractionManager`)**: Uses `contextvars` (`current_session_id`, `current_agent_name`, `current_ws_callback`) and `asyncio.Future` so an async `@tool` (`ask_user_question`) suspends only the active agent coroutine while keeping FastAPI's WebSocket loop responsive.
  - **WebSocket Protocol**: Backend emits `type: "user_question"` with `{ question_id, question, options, multi_select, allow_custom }`; frontend replies with `action: "answer_question"`. Cancellation (`action: "cancel"`) cleans up all pending futures for that session.
  - **Frontend (`QuestionPanel`)**: Mounted directly above `PromptInput` in [ChatWindow.tsx](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/frontend/src/renderer/components/ChatWindow.tsx#L205) with support for single-select radio cards, multi-select checkboxes, and optional custom text input.

---

## 3. Multi-Agent Orchestration

### 3.1 Dynamic Task DAG & Subagent Activation Tree
- **Current Gap**: [OrchestratorAgent](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agents/orchestrator_agent.py) produces a static sequential `List[SubTask]`, and [agent_flow.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agent_flow.py) steps through `current_task_index` one by one.
- **Improvement**: Upgrade to a **Dynamic Task DAG** where:
  - Independent subtasks can execute concurrently via `asyncio.gather` / `asyncio.TaskGroup`.
  - The orchestrator can add, skip, or re-plan downstream tasks based on intermediate subtask results.
  - Child subagents can run with isolated or inherited context depending on the task.

---

## 4. Unified Extensibility: UI Agents, MCP Runtime & Plugins

### 4.1 Wiring UI-Created `CustomAgent`s into Runtime
- **Current Gap**: [CustomAgent](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/models/models.py#L18-L31) CRUD and UI in [custom_agents.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/routers/custom_agents.py) and [SettingsPage.tsx](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/frontend/src/renderer/components/SettingsPage.tsx) exist, but [OrchestratorAgent._format_agent_registry](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agents/orchestrator_agent.py#L68-L84) only reads `agent_registry.json` and [agent_flow.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agent_flow.py#L31-L48) hardcodes built-in agents.
- **Improvement**: Build a unified `AgentFactory` and dynamic registry that merges:
  1. Built-in agents (`agent_registry.json`)
  2. Active UI-created `CustomAgent` rows (using [provide_llm](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/agents/model_providers/llm_providers.py#L13-L60), their `SKILL.md` instructions, and attached MCP servers)
  3. Folder-based plugin agents

### 4.2 Runtime MCP Tool Bridge (`MCPSessionPool`)
- **Current Gap**: [mcp_servers.py](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/backend/routers/mcp_servers.py) supports `stdio`, `sse`, OAuth discovery (`oauth_manager`), and `list_tools()` for health checks, but MCP tools are not bound as callable tools during agent execution.
- **Improvement**: Implement `MCPSessionPool` using `AsyncExitStack` to connect to each attached `MCPServer` for the duration of a subtask, wrap `tools/list` entries into namespaced LangChain `StructuredTool`s (`<server>__<tool>`), and route all `call_tool` invocations through `ToolGuard` and output spilling.

### 4.3 Folder-Based Plugin System (`~/.openagents/plugins/`)
- **Improvement**: Allow users and developers to extend OpenAgents by dropping a plugin directory containing:
  - `plugin.json`: Manifest (ID, version, enabled toggle, capabilities, permissions).
  - `tools.py`: Custom Python `@tool` functions.
  - `agents.py`: Custom subagent definitions.
  - `hooks.py`: Lifecycle interceptors (`on_turn_start`, `on_tool_admit`, `on_step_end`) for RAG injection, custom guards, or telemetry.
  - `skills/`: `SKILL.md` procedural guides.
  - `mcp.json`: Bundled MCP server definitions.

### 4.4 Shareable Plugin Import / Export (`.zip`)
- **Improvement**: Add UI actions in [SettingsPage.tsx](file:///Volumes/Disk%20D/Projects/Personal/OpenAgents/frontend/src/renderer/components/SettingsPage.tsx) to export any UI-created `CustomAgent` (with its skills and sanitized MCP server templates) as a `.zip` plugin bundle, and drag-and-drop install `.zip` plugins directly from the UI.

---

## Recommended Implementation Phases

| Phase | Focus | Key Deliverables |
| :--- | :--- | :--- |
| **Phase 1** | **UI Agents & MCP Runtime** | `MCPSessionPool` (`StructuredTool` bridge), `AgentFactory`, dynamic `OrchestratorAgent` registry, unified `execute_subtask_node`. |
| **Phase 2** | **Interactive Clarification & Safety** | `InteractionManager` + `ask_user_question` tool, `<QuestionPanel />` above `PromptInput`, `ToolGuard` approval gates, Tool Output Spilling. |
| **Phase 3** | **Event Sourcing & Turn Engine** | `SessionEvent` SQLite table, `TurnEngine` step lifecycle, Context Compaction, session resume. |
| **Phase 4** | **Plugin System & Dynamic DAG** | `PluginManager` (`~/.openagents/plugins/`), lifecycle `hooks.py`, `.zip` import/export, parallel Task DAG execution. |
