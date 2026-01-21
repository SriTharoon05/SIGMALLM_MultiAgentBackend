import os
from langchain_openai import AzureChatOpenAI

router_llm = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)

# 1. Define Valid Categories clearly
VALID_INTENTS = ["timesheet", "lms", "documents", "hubspot", "ubtilookup", "general"]

SYSTEM_TEMPLATE = """You are an expert intent classifier for an enterprise chatbot.

Your job is to map the USER INPUT to exactly one of the following categories:
1. **timesheet**: If user wants to fill timesheet, Logging hours, projects, week ending dates, saving/submitting.
2. **lms**: Leave, holidays, attendance, dashboard, employee stats.
3. **documents**: Technical docs, internal projects, code references, how-to guides.
4. **hubspot**: CRM, companies, contacts, deals, tasks.
5. **ubtilookup**: UBTI company info, services, "about us", leadership.
6. **general**: Greetings, small talk, questions about the bot itself.

### CRITICAL RULES
1. **Context is King**: Look at the "PREVIOUS CONVERSATION". If the AI just asked a question (e.g., "Which project?"), the user's answer (e.g., "Alpha") MUST be classified as the same category (e.g., "timesheet"), even if it has no keywords.
2. **Tie-Breaking**: If the input matches multiple (e.g., "Project leave"), prioritize the current active conversation topic.
3. **Output**: Return ONLY the raw category name (lowercase). Do not add punctuation.
"""

def classify_intent(prompt: str, history: str = "") -> str:
    # 2. Handle empty history more cleanly for the LLM
    context_text = history if history else "No previous conversation."

    user_message_content = f"""### PREVIOUS CONVERSATION
{context_text}

### USER INPUT
{prompt}
"""

    messages = [
        {"role": "system", "content": SYSTEM_TEMPLATE},
        {"role": "user", "content": user_message_content}
    ]
    
    try:
        response = router_llm.invoke(messages)
        intent = response.content.strip().lower()

        # 3. Safety Check: If LLM hallucinates a new category, default to general
        if intent not in VALID_INTENTS:
            # Fallback logic: check if "timesheet" is in the intent string just in case
            if "timesheet" in intent: return "timesheet"
            return "general"
            
        return intent

    except Exception as e:
        print(f"Router Error: {e}")
        return "general"