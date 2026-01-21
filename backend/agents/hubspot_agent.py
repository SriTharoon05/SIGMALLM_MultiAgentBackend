import os
from langchain_openai import AzureChatOpenAI
from langchain.agents import create_agent
from backend.tools import fetch_hubspot_companies, fetch_hubspot_tasks

chat_model = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)

def get_hubspot_agent(checkpointer):
    tools = [fetch_hubspot_companies, fetch_hubspot_tasks]
    system_prompt = """You are a HubSpot Assistant. Help users find companies and tasks.
    USE `fetch_hubspot_companies` tool if looking for companies and `fetch_hubspot_tasks` tool if looking for tasks.
    """
    
    agent = create_agent(
        model=chat_model,
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        debug=True
    )
    return agent