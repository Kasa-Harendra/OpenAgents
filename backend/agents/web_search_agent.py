import sys
import os

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(os.path.dirname(current_dir))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from langchain_community.tools import DuckDuckGoSearchResults
from langchain.tools import tool
from langchain.agents import create_agent
import os

from backend.agents.toolkits.web_search_toolkit import WebSearchToolkit
from backend.agents.toolkits.interaction_toolkit import InteractionToolkit
from backend.agents.model_providers.agent_llms import get_agent_llm
from backend.agents.prompts.prompts import (
    RESEARCH_PROMPT,
    append_clarification_instruction,
    get_agent_system_prompt,
    get_structured_prompt,
)
from backend.services.output_spiller import wrap_tools_with_spilling
from backend.services.tool_guard import wrap_tools_with_guard

toolkit = WebSearchToolkit()
interaction_toolkit = InteractionToolkit()
tools = wrap_tools_with_guard(wrap_tools_with_spilling(toolkit.get_tools() + interaction_toolkit.get_tools()))

def get_agent():
    model = get_agent_llm('ResearchAgent')
    if not model:
        return None
        
    prompt_str = append_clarification_instruction(
        get_agent_system_prompt('ResearchAgent', RESEARCH_PROMPT)
    )
    structured_system_prompt = get_structured_prompt(model, prompt_str)

    return create_agent(
        model, 
        tools,
        system_prompt=structured_system_prompt,
        name="ResearchAgent"
    )

agent = None # Deprecated, use get_agent()

def main():
    events = agent.stream(
        {
            "messages": [
                ("user", "What DSA concepts are covered in geeksforgeeks.org")
            ]
        },
        stream_mode="values",
    )

    for event in events:
        event["messages"][-1].pretty_print()

if __name__ == "__main__":
    main()