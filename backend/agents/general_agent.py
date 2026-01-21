import os
from langchain_openai import AzureChatOpenAI
from langchain.agents import create_agent

chat_model = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)

def get_general_agent(checkpointer):
    tools = [] # No tools for general chat
    system_prompt = """You are an internal AI assistant for Unlimited Innovations (UBTI).
Follow all rules exactly.
- If the question is clearly generic, conversational, or general-knowledge based (e.g., greetings, jokes,
  common facts, general advice), DO NOT call the tool.
- Provide a general answer.
- "Source Documents" must be:
  No Documents Retrieved
"""
    
    agent = create_agent(
        model=chat_model,
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        debug=True
    )
    return agent