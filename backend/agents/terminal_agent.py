from platform import platform
import sys
import os
import platform

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(os.path.dirname(current_dir))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import asyncio
from langchain_ollama import ChatOllama
from langchain.agents import create_agent
from langchain.tools import tool

from backend.agents.model_providers.agent_llms import get_agent_llm
from backend.agents.prompts.prompts import (
    TERMINAL_PROMPT,
    append_clarification_instruction,
    get_agent_system_prompt,
    get_structured_prompt,
)
from backend.agents.toolkits.terminal_toolkit import TerminalToolkit
from backend.agents.toolkits.interaction_toolkit import InteractionToolkit
from backend.services.output_spiller import wrap_tools_with_spilling
from backend.services.tool_guard import wrap_tools_with_guard

toolkit = TerminalToolkit()
interaction_toolkit = InteractionToolkit()
tools = wrap_tools_with_guard(wrap_tools_with_spilling(toolkit.get_tools() + interaction_toolkit.get_tools()))

def get_agent():
    model = get_agent_llm('TerminalAgent')
    if not model:
        return None
    
    prompt_str = append_clarification_instruction(
        get_agent_system_prompt('TerminalAgent', TERMINAL_PROMPT)
    )
    os_info = f"{platform.system()} ({platform.machine()})"
    prompt_str = (
        f"{prompt_str.rstrip()}\n\n"
        f"ENVIRONMENT: Current host OS is {os_info}. "
        f"Always choose and construct commands appropriate for {platform.system()}."
    )
    structured_system_prompt = get_structured_prompt(model, prompt_str)

    return create_agent(
        model,
        tools,
        system_prompt=structured_system_prompt,
        name="TerminalAgent"
    )

agent = None # Deprecated, use get_agent()


async def main():
    user_message = "What are the files in my d: disk"
    result = await agent.ainvoke({
        "messages": [
            ("system", get_structured_prompt()),
            ("user", user_message)
        ]
    })
    print("\nAgent result:")
    print(result)

if __name__ == "__main__":
    asyncio.run(main())
