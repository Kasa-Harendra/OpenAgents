import json
from typing import Any, Dict, List, Optional, Union

from langchain.tools import BaseTool, tool
from pydantic import BaseModel, Field

from backend.services.interaction_manager import (
    get_interaction_context,
    interaction_manager,
)


class QuestionOptionInput(BaseModel):
    """A single selectable choice presented to the user."""

    label: str = Field(..., description="Short display label for this choice.")
    description: Optional[str] = Field(
        default=None,
        description="Optional short detail about this choice (e.g. file size, path, signal strength).",
    )


class AskUserQuestionInput(BaseModel):
    """Schema for asking the user a clarifying question mid-execution."""

    question: str = Field(
        ...,
        description="Clear, concise question to ask the user.",
    )
    options: Optional[List[QuestionOptionInput]] = Field(
        default=None,
        description="Concrete choices discovered from the environment.",
    )
    multi_select: bool = Field(
        default=False,
        description="Set true when the user may select multiple options.",
    )
    allow_custom: bool = Field(
        default=True,
        description="Set true to allow the user to type a custom free-text response.",
    )


@tool("ask_user_question", args_schema=AskUserQuestionInput)
async def ask_user_question(
    question: str,
    options: Optional[List[Union[QuestionOptionInput, str, Dict[str, Any]]]] = None,
    multi_select: bool = False,
    allow_custom: bool = True,
) -> str:
    """
    Pause execution and ask the user for clarification or to choose among options.
    Use this after discovering real options (e.g. files, branches, Wi-Fi networks,
    accounts) when the user's request is ambiguous. Never fabricate options.
    """
    ctx = get_interaction_context()
    if ctx is None:
        return json.dumps(
            {
                "status": "unavailable",
                "answers": [],
                "custom_text": None,
                "message": "No active interaction context is available.",
            }
        )

    serialized_options: Optional[List[Union[str, Dict[str, Any]]]] = None
    if options:
        serialized_options = [
            opt.model_dump() if isinstance(opt, BaseModel) else opt
            for opt in options
        ]

    manager = ctx.manager or interaction_manager
    result = await manager.ask_question(
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        step_index=ctx.step_index,
        agent_name=ctx.agent_name,
        question=question,
        options=serialized_options,
        multi_select=multi_select,
        allow_custom=allow_custom,
        callback=ctx.callback,
        timeout_seconds=ctx.timeout_seconds,
    )
    return json.dumps(result, ensure_ascii=False)


class InteractionToolkit:
    """Toolkit exposing interactive user-clarification tools."""

    def get_tools(self) -> List[BaseTool]:
        return [ask_user_question]
