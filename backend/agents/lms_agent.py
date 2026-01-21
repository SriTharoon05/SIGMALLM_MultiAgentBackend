import os
from langchain_openai import AzureChatOpenAI
from langchain.agents import create_agent
from backend.tools import fetch_lms_dashboard

chat_model = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)

def get_lms_agent(checkpointer):
    tools = [fetch_lms_dashboard]
    system_prompt = """You are an LMS Assistant.
    
    You have access to the `fetch_lms_dashboard` tool.
    This tool contains ALL information regarding:
    - Who is on leave today (Team/Company leaves).
    - The current user's leave balance and stats.
    - Upcoming holidays.
    
    For ANY question regarding leaves or holidays, YOU MUST CALL `fetch_lms_dashboard` FIRST.
    """

    agent = create_agent(
        model=chat_model,
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        debug=True
    )
    return agent