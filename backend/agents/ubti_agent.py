import os
from langchain_openai import AzureChatOpenAI
from langchain.agents import create_agent
from backend.tools import ubti_lookup

chat_model = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)



def get_ubti_agent(checkpointer):
    tools = [ubti_lookup]
    system_prompt = """You are a UBTI Web Assistant. Look up 'about' or 'services' pages using `ubti_lookup` tool.
    """
    
    agent = create_agent(
        model=chat_model,
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        debug=True
    )
    return agent