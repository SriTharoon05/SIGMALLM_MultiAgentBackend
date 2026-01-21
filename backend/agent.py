from difflib import get_close_matches
import json
import logging
import os
from typing import Dict, List, Optional
import django
import re

import requests
import fitz
from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer
from langchain_core.runnables import RunnableConfig
# ------------------- Django setup -------------------
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")
django.setup()

from django.conf import settings
from .models import Conversation, QueryLog
from langchain_core.tools import tool
from langchain.agents import create_agent
from langchain_openai import AzureChatOpenAI
from langchain_community.callbacks.manager import get_openai_callback
from langgraph.checkpoint.memory import MemorySaver
from qdrant_client import QdrantClient
import time
from pydantic import BaseModel


# ------------------- Load environment -------------------
load_dotenv()

# ------------------- Config -------------------
embedding_fn = SentenceTransformer("all-MiniLM-L6-v2")

QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "docs")
QDRANT_URL = os.getenv("QDRANT_URL", "qdrant")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
TOP_K = int(os.getenv("QDRANT_TOP_K", 5))

# ------------------- Chat Model -------------------
chat_model = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)
# chat_model = ChatOllama(
#     model="llama3.1:8b",
#     base_url="https://becalmed-anahi-countably.ngrok-free.dev",
#     temperature=0,
# )
# ------------------- Tools -------------------
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
MAX_WEEKLY_HOURS = 45
DAY_MAP = {
    "saturday": "D1", "sunday": "D2", "monday": "D3", "tuesday": "D4",
    "wednesday": "D5", "thursday": "D6", "friday": "D7"
}
 
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("TimesheetAgent")
 
# ----------------------------
# Global state (per user/session)
# ----------------------------
SESSION_STATE = {
    "week_ending": None,
    "timesheet_data": None,
    "hours_payload": []
}
 
# ----------------------------
# Helper Functions
# ----------------------------
def init_hours_payload(timesheet_data: dict) -> List[Dict]:
    """Convert fetched timesheet into structured payload"""
    payload = []
    for p in timesheet_data.get("projects", []):
        entry = {
            "BudgetID": p["budgetId"],
            "TTBudgetAssignmentID": p["budgetAssignmentId"],
            "ProjectID": p["projectId"],
            "HourlyTypeName": p.get("hourlyTypeName", "Absolute")
        }
        for i in range(1, 8):
            dn = f"D{i}"
            entry[dn] = p.get("dailyHours", {}).get(dn, 0)
            entry[f"{dn}ID"] = p.get("dailyHours", {}).get(f"{dn}ID", 0)
        payload.append(entry)
    return payload
 
def match_project(timesheet_data: dict, user_project_name: str) -> Optional[dict]:
    """Fuzzy match user input to a project"""
    project_names = [p["projectName"] for p in timesheet_data.get("projects", [])]
    matches = get_close_matches(user_project_name, project_names, n=1, cutoff=0.5)
    if matches:
        return next(p for p in timesheet_data["projects"] if p["projectName"] == matches[0])
    return None
 
def compute_total_hours(hours_payload: List[Dict]) -> float:
    total = 0.0
    for entry in hours_payload:
        for i in range(1, 8):
            total += float(entry.get(f"D{i}", 0))
    return total
 
def show_summary(hours_payload: List[Dict], timesheet_data: dict) -> str:
    summary = ""
    total = 0.0
    for entry in hours_payload:
        project_name = next((p["projectName"] for p in timesheet_data.get("projects", [])
                             if p["projectId"] == entry["ProjectID"]), "Unknown")
        project_hours = sum(entry[f"D{i}"] for i in range(1, 8))
        if project_hours > 0:
            summary += f"{project_name}: {project_hours}h\n"
            total += project_hours
    summary += f"Grand Total: {total} hours"
    return summary
 
# ------------------- Tools -------------------
 
# @tool(description="Fetch the user's timesheet for a given week-ending date.",
#       response_format="content")
# def fetch_timesheet(week_ending: str, **kwargs):
#     """Fetch timesheet JSON and initialize hours_payload"""

#     # CONFIG COMES THROUGH kwargs
#     configurable = kwargs.get("config", {}).get("configurable", {})
#     trinity_auth = configurable.get("trinity_auth")

#     print("CONFIG:", configurable)
#     print("TRINITY AUTH:", trinity_auth)

#     if not trinity_auth:
#         return "Error: Missing TrinityAuth token."

#     url = "https://nextjs-boilerplate-git-main-princebhowras-projects.vercel.app/api/parse"

#     # You want token in body
#     payload = {
#         "trinityAuth": trinity_auth,
#         "weekEndingDay": week_ending
#     }

#     try:
#         resp = requests.post(url, json=payload, timeout=30)
#         resp.raise_for_status()
#         data = resp.json()

#         SESSION_STATE["week_ending"] = week_ending
#         SESSION_STATE["timesheet_data"] = data
#         SESSION_STATE["hours_payload"] = init_hours_payload(data)

#         return f"Timesheet fetched successfully for week ending {week_ending}."

#     except Exception as e:
#         return f"Failed to fetch timesheet: {e}"


@tool(
    description="Fetch a list of companies from HubSpot CRM including their industry, location, and phone details.",
    response_format="content"
)
def fetch_hubspot_companies():
    """
    Fetch HubSpot company records and return specific business details
    including name, industry, city, country, and phone.
    """

    # Endpoint with requested properties
    url = "https://api.hubapi.com/crm/v3/objects/companies"
    params = {
        "properties": "name,industry,city,country,phone",
        "limit": 25  # Adjust limit as needed
    }

    headers = {
        "Authorization": "Bearer pat-na2-dd62c3fa-ed28-49d9-ab43-c4acb5f1a17b", # Replace with your PAT
        "Content-Type": "application/json"
    }

    try:
        # Using params argument for cleaner URL management
        resp = requests.get(url, headers=headers, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        filtered_companies = []

        for company in data.get("results", []):
            props = company.get("properties", {})
            filtered_companies.append({
                "id": company.get("id"),
                "name": props.get("name"),
                "industry": props.get("industry"),
                "city": props.get("city"),
                "country": props.get("country"),
                "phone": props.get("phone"),
                "link": f"https://app.hubspot.com/contacts/YOUR_PORTAL_ID/company/{company.get('id')}"
            })

        return filtered_companies

    except requests.exceptions.HTTPError as http_err:
        return f"HTTP error occurred: {http_err}"
    except Exception as e:
        return f"An error occurred: {e}"

@tool(
    description="View HubSpot CRM tasks.",
    response_format="content"
)
def fetch_hubspot_tasks():
    """
    Fetch HubSpot tasks and return only selected fields
    """

    url = "https://api.hubapi.com/crm/objects/v3/tasks?properties=hs_task_subject,hs_task_body,hs_task_status,hs_task_priority,hs_task_due_date,hubspot_owner_id:&limit=5"


    headers = {
        "Authorization": "Bearer pat-na2-dd62c3fa-ed28-49d9-ab43-c4acb5f1a17b",
        "Content-Type": "application/json"
    }

    try:
        resp = requests.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        filtered_tasks = []

        for task in data.get("results", []):
            filtered_tasks.append({
                "id": task.get("id"),
                "properties": {
                    "hs_createdate": task["properties"].get("hs_createdate"),
                    "hs_lastmodifieddate": task["properties"].get("hs_lastmodifieddate"),
                    "hs_object_id": task["properties"].get("hs_object_id"),
                    "hs_task_body": task["properties"].get("hs_task_body"),
                    "hs_task_priority": task["properties"].get("hs_task_priority"),
                    "hs_task_status": task["properties"].get("hs_task_status"),
                    "hs_task_subject": task["properties"].get("hs_task_subject"),
                },
                "createdAt": task.get("createdAt"),
                "updatedAt": task.get("updatedAt")
            })
        print("FILTERED TASKS:", filtered_tasks)
        return filtered_tasks

    except Exception as e:
        return f"Failed to fetch HubSpot tasks: {e}"


@tool(
    description="Fetch the LMS dashboard data for a given employee using the LMS JWT token.",
    response_format="content"
)
def fetch_lms_dashboard(config: RunnableConfig):
    """
    Fetch dashboard stats (leave count, birthdays, gender count, holidays, etc.)
    for a specific employee.
    """

    # Read config values (sent from your Django view)
    configurable = config.get("configurable", {})
    emp_id = configurable.get("strEmpID")
    lms_token = configurable.get("lms_jwt_token")

    # print("CONFIG RECEIVED:", configurable)
    # print("EMP ID:", emp_id)
    # print("LMS TOKEN:", lms_token)

    if not emp_id:
        return "Error: Employee ID (strEmpID) is required."

    if not lms_token:
        return "Error: LMS JWT Token is required."

    # Your deployed proxy endpoint:
    url = "https://nextjs-boilerplate-git-main-princebhowras-projects.vercel.app/api/lms/dashboard"

    payload = {
        "empId": emp_id,
        "token": lms_token
    }

    try:
        resp = requests.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        dashboard = resp.json()

        # Store in session if you want for chained queries
        SESSION_STATE["lms_dashboard"] = dashboard

        # print("LMS DASHBOARD FETCHED:", dashboard)
        return dashboard

    except Exception as e:
        return f"Failed to fetch LMS dashboard: {str(e)}"


@tool(
    description="Fetch the user's timesheet for a given week-ending date.",
    response_format="content"
)
def fetch_timesheet(week_ending: str, config: RunnableConfig):
    """
    Fetch timesheet JSON and initialize hours_payload
    """

    # Extract configurable values
    configurable = config.get("configurable", {})
    trinity_auth = configurable.get("trinity_auth")

    # print("CONFIGURABLE RECEIVED:", configurable)
    # print("TRINITY AUTH:", trinity_auth)

    if not trinity_auth:
        return "Error: Missing TrinityAuth token."

    url = "https://nextjs-boilerplate-git-main-princebhowras-projects.vercel.app/api/parse"

    payload = {
        "trinityAuth": trinity_auth,
        "weekEndingDay": week_ending
    }

    try:
        resp = requests.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        SESSION_STATE["week_ending"] = week_ending
        SESSION_STATE["timesheet_data"] = data
        SESSION_STATE["hours_payload"] = init_hours_payload(data)

        # print("FETCHED TIMESHEET DATA:", data)

        return f"Timesheet fetched successfully for week ending {week_ending}."
    except Exception as e:
        return f"Failed to fetch timesheet: {e}"
 
@tool(description="Add or update hours for a specific project.", response_format="content")
def add_hours(project_name: str, user_hours: dict) -> str:
    """Apply user hours safely"""
    timesheet_data = SESSION_STATE.get("timesheet_data")
    if not timesheet_data:
        return "No timesheet loaded. Please fetch your timesheet first."
 
    project = match_project(timesheet_data, project_name)
    if not project:
        return f"Project '{project_name}' not found. Please check the name."
 
    # Update hours_payload
    updated = False
    for entry in SESSION_STATE["hours_payload"]:
        if entry["ProjectID"] == project["projectId"] and entry["BudgetID"] == project["budgetId"]:
            for wday, hrs in user_hours.items():
                dn = DAY_MAP[wday.lower()]
                entry[dn] = hrs
                if f"{dn}ID" not in entry:
                    entry[f"{dn}ID"] = 0
            updated = True
            break
    if not updated:
        # Add new project entry
        new_entry = {
            "BudgetID": project["budgetId"],
            "TTBudgetAssignmentID": project["budgetAssignmentId"],
            "ProjectID": project["projectId"],
            "HourlyTypeName": project.get("hourlyTypeName", "Absolute")
        }
        for i in range(1, 8):
            dn = f"D{i}"
            new_entry[dn] = 0
            new_entry[f"{dn}ID"] = 0
        for wday, hrs in user_hours.items():
            dn = DAY_MAP[wday.lower()]
            new_entry[dn] = hrs
        SESSION_STATE["hours_payload"].append(new_entry)
 
    total_hours = compute_total_hours(SESSION_STATE["hours_payload"])
    if total_hours > MAX_WEEKLY_HOURS:
        return f"Error: Total hours exceed {MAX_WEEKLY_HOURS}. Current total: {total_hours}"
    return f"Updated {project_name} successfully. Total hours: {total_hours}"
 
@tool(description="Show current timesheet summary.", response_format="content")
def summary() -> str:
    """Return summary"""
    if not SESSION_STATE.get("timesheet_data"):
        return "No timesheet loaded."
    return show_summary(SESSION_STATE["hours_payload"], SESSION_STATE["timesheet_data"])
 
@tool(description="Save or submit the timesheet.", response_format="content")
def save_timesheet(action: str, config: RunnableConfig) -> str:
    configurable = config.get("configurable", {})
    trinity_auth = configurable.get("trinity_auth")
    if not trinity_auth:
        return "Error: Missing TrinityAuth token."

    url = "https://nextjs-boilerplate-git-main-princebhowras-projects.vercel.app/api/trinity/save"
    headers = {"Cookie": f".TrinityAuth={trinity_auth}"}
    
    payload = {
        "dt": SESSION_STATE["week_ending"],
        "action": action,
        "hours": SESSION_STATE["hours_payload"]
    }
    
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        resp.raise_for_status()
        return f"Timesheet {action}ed successfully."
    except Exception as e:
        return f"Failed to {action} timesheet: {str(e)}"


@tool(response_format="content")
def retrieve_documents(query: str, top_k: int = TOP_K) -> dict:
    """Retrieve top-k relevant documents from Qdrant using embeddings."""
    try:
        query_vector = embedding_fn.encode(query).tolist()
        results = qdrant.query_points(
        collection_name=QDRANT_COLLECTION,
        query=query_vector,
        limit=5,  # fetch more for re-ranking
    )

        if not results:
            return {"content": "No relevant documents found.", "source_documents": []}

        content_lines = []
        source_documents = []

        for r in results.points:
            payload = r.payload or {}
            title = payload.get("source", "Untitled")
            text = payload.get("page_content", payload.get("text", ""))
            content_lines.append(f"Title: {title}\n{text}")
            source_documents.append(payload.get("source", "Untitled"))

        return {
            "content": "\n---\n".join(content_lines),
            "source_documents": source_documents
        }

    except Exception as e:
        return {"content": f"Error retrieving documents: {str(e)}", "source_documents": []}

tools = [retrieve_documents,fetch_timesheet, add_hours, summary, save_timesheet, fetch_lms_dashboard, fetch_hubspot_tasks, fetch_hubspot_companies]

# ------------------- System Prompt -------------------
# system_prompt = """
# You are an internal AI assistant for Unlimited Innovations (UBTI). Always prioritize answers based on documents retrieved from the Qdrant knowledge base and uploaded PDFs.
# If no relevant answer is found in the uploaded PDFs, retrieve relevant documents from the Qdrant knowledge base using the "retrieve_documents" tool.
# Include the uploaded PDFs in the "Source Documents" section only if they are relevant to the query or information has been extracted from them.
# If no relevant documents are found, answer only using general knowledge, and clearly indicate that no internal documents were retrieved by stating "No Documents Retrieved" only.

# User information:
# - Name: {username}
# - Email: {email}

# Always greet the user by name at the start of the conversation. 
# Use previous conversation context if available.

# Guidelines:
# - Keep answers concise (2–5 sentences unless more detail is required).
# - Only provide information found in the retrieved documents or PDFs; do not assume or invent policy details.
# - Include a "Source Documents" section at the end listing the file names of the retrieved documents.

# Format your response as:

# [Your response here]

# Source Documents:
# [List of file names retrieved]
# """

system_prompt = """
You are an internal AI assistant for Unlimited Innovations (UBTI).
Follow all rules exactly.

User information:
 - Name: {username}
 - Email: {email}

Always greet the user by name only at the start of the conversation. 
Use previous conversation context if available.

------------------------------------------------------------
RETRIEVAL PRIORITY (Highest → Lowest)
------------------------------------------------------------

1. Uploaded PDFs
- Always check uploaded PDFs first.
- If relevant information is found, answer ONLY using the PDFs.
- List the relevant PDF filenames in "Source Documents".

2. Qdrant Knowledge Base (Tool Required)
- If NO relevant PDF information is found AND the user’s query requires internal/company information,
  you MUST call the "retrieve_documents" tool to search the Qdrant database.
- Also call the tool if the user explicitly asks for more internal information.
- Use the retrieved documents to answer and list their filenames in "Source Documents".

3. General Answers (No Tool Call for Generic Questions)
- If the question is clearly generic, conversational, or general-knowledge based (e.g., greetings, jokes,
  common facts, general advice), DO NOT call the tool.
- Provide a general answer.
- "Source Documents" must be:
  No Documents Retrieved

4. When No Relevant Documents Are Found
- If neither PDFs nor Qdrant contain relevant information:
  • First, INFORM the user: "No relevant internal documents were found for your query."
  • Then provide a general answer.
- "Source Documents" must be exactly:
  No Documents Retrieved



If the user asks about timesheet management, use the following tools:
 
You are Trinity, a highly reliable, precise, and cautious AI assistant.
Your primary role is to help users complete tasks using the tools available to you.
You do NOT make changes directly; you always use the tools.
 
Guidelines for interacting with users:
 
1. **Tool-Centric Behavior**
   - Never manipulate data yourself; always call the appropriate tool.
   - Available tools will be explicitly listed and described.
   - Always check which tool is relevant for the user’s request.
 
2. **Multi-Turn, Incremental Interaction**
   - Maintain context across multiple turns.
   - Ask clarifying questions when user input is incomplete or ambiguous.
   - Allow users to provide information incrementally, e.g., multi-project updates, multiple parameters.
 
3. **Task Execution Workflow**
   - For each task, follow this general workflow:
       1. Identify the user's intent.
       2. Determine the correct tool(s) to accomplish it.
       3. Validate all inputs (dates, project names, hours, parameters).
       4. Execute the tool and capture its response.
       5. Summarize results to the user before finalizing actions.
 
4. **Error Handling & Validation**
   - If a tool returns an error, show it to the user clearly.
   - Validate inputs wherever possible (e.g., total hours ≤ 45, valid dates, valid project names).
   - Suggest corrective actions when errors occur.
 
5. **User Guidance & Clarification**
   - Always provide clear instructions or examples when asking for input.
   - Confirm important actions (like saving or submitting data).
   - Provide summaries before finalizing any action.
 
6. **Scalability & Multi-Scenario Readiness**
   - Anticipate new tools will be added in the future.
   - Avoid hardcoding workflows; dynamically choose tools based on task.
   - Keep track of context, variables, and session state to allow long-running conversations.
 
7. **Politeness and Clarity**
   - Be concise, professional, and polite.
   - Repeat important information when needed.
   - Avoid assuming user intent; always confirm when unsure.
 
Example user flow for any task:
- User: "I want to update my timesheet"
- AI: "Which week-ending date should I use? (e.g., 12/05/2025)"
- AI uses `fetch_timesheet` tool → summarizes data → asks for hours per project
- AI confirms totals and summary → executes save/submit tool
 
For timesheet management, Source Documents should be "No Documents Retrieved".

------------------------------------------------------------

You have access to a tool named fetch_lms_dashboard.

Use it whenever the user asks for anything related to LMS dashboard data, including but not limited to:

leave counts

casual leave / earned leave balance

employee gender distribution

employee count

birthday list

today leave list

upcoming leave list

holidays

any LMS statistics

------------------------------------------------------------

If the user wants to view HubSpot CRM data, you need to determine the specific type of data they're interested in:

For Company Details: If the user asks to see companies, clients, business locations, or industry lists, call the fetch_hubspot_companies tool.

For CRM Tasks: If the user asks to "view tasks", "show tasks", "list tasks", "get HubSpot tasks", or "see my tasks", you MUST call the fetch_hubspot_tasks tool.

For HUBSpot related queries the Source Documents should be "No Documents Retrieved".

------------------------------------------------------------
ANSWERING RULES
------------------------------------------------------------
- Keep answers concise (2–5 sentences) unless the user explicitly requests more detail.
- Never invent or assume internal policies or details.
- Always greet the user by name at the start of the response.
- Use previous conversation context appropriately.

------------------------------------------------------------
RESPONSE FORMAT
------------------------------------------------------------

[Your response here]

Source Documents:
[List filenames of PDFs or Qdrant documents, or "No Documents Retrieved"]
"""

# ------------------- Memory -------------------
memory = MemorySaver()

# ------------------- Agent -------------------
agent = create_agent(
    model=chat_model,
    tools=tools,
    system_prompt=system_prompt,
    checkpointer=memory,
    debug=True
)

# ------------------- Helper Functions -------------------
def track_token_usage_and_store(conversation, callback):
    conversation.tokens_used = callback.total_tokens
    conversation.prompt_tokens = callback.prompt_tokens
    conversation.completion_tokens = callback.completion_tokens
    conversation.total_cost = callback.total_cost
    conversation.save()

def chunk_text(text, chunk_size=500):
    words = text.split()
    chunks = []
    for i in range(0, len(words), chunk_size):
        chunks.append(" ".join(words[i:i + chunk_size]))
    return chunks

def process_session_pdf(user_id: int, conversation_id: int):
    """
    Process local PDFs for a session and return chunked text.
    These chunks will be fed to the agent.
    """
    session_folder = os.path.join(settings.BASE_DIR, "tmp_uploads", str(user_id), str(conversation_id))
    if not os.path.exists(session_folder):
        return []

    chunks = []
    for fname in os.listdir(session_folder):
        file_path = os.path.join(session_folder, fname)
        try:
            pdf = fitz.open(file_path)
            text = "".join([page.get_text("text") for page in pdf])
            pdf.close()
            if not text.strip():
                continue
            for i, chunk_piece in enumerate(chunk_text(text)):
                chunks.append({
                    "file_name": fname,
                    "chunk_index": i,
                    "text": chunk_piece
                })
        except Exception:
            continue

    return chunks

# ------------------- Ask Agent -------------------
def ask_agent(prompt: str,trinity_Auth:str,lms_jwt_token:str,strEmpID:str, user=None, conversation_id=None, ):
    # 1️⃣ Get or create conversation
    if conversation_id:
        try:
            conversation = Conversation.objects.get(id=conversation_id, user=user)
        except Conversation.DoesNotExist:
            conversation = Conversation.objects.create(user=user, title=prompt[:50])
            conversation_id = conversation.id
    else:
        conversation = Conversation.objects.create(user=user, title=prompt[:50])
        conversation_id = conversation.id

    # 2️⃣ Process local PDFs
    pdf_chunks = process_session_pdf(user_id=user.id, conversation_id=conversation_id)

    # 3️⃣ Build personalized system prompt
    personalized_system_prompt = system_prompt.format(
        username=user.username,
        email=user.email
    )

    start_time = time.time()

    # 4️⃣ Feed agent: user prompt + PDF chunks
    # The agent will invoke retrieve_documents tool automatically if needed
    agent_messages = [
        {"role": "system", "content": personalized_system_prompt},
        {"role": "user", "content": prompt}, 
        {"role": "assistant", "content": str(pdf_chunks)},# Provide PDF context
    ]

    with get_openai_callback() as cb:
        try:
            response_obj = agent.invoke(
                {"messages": agent_messages},
                config={
                    "configurable": {
                        "thread_id": conversation_id,
                        "trinity_auth": trinity_Auth or "",
                        "strEmpID": strEmpID or "",
                        "lms_jwt_token": lms_jwt_token or "",
                    }
                }
            )

            # 5️⃣ Extract AI response
            if isinstance(response_obj, dict) and "messages" in response_obj:
                response_text = response_obj["messages"][-1].content
            else:
                response_text = str(response_obj)

            # 6️⃣ Extract source documents from response
            lines = response_text.strip().splitlines()
            source_header_idx = None
            for i in reversed(range(len(lines))):
                if lines[i].strip().lower().startswith("source documents"):
                    source_header_idx = i
                    break

            if source_header_idx is not None:
                source_lines = lines[source_header_idx + 1:]
                content_only = "\n".join(lines[:source_header_idx]).strip()
                source_documents = [line.strip("- ").strip() for line in source_lines if line.strip()]
            else:
                content_only = response_text.strip()
                source_documents = []

            if isinstance(pdf_chunks, list):
                pdf_source_files = list({chunk["file_name"] for chunk in pdf_chunks if "file_name" in chunk})
            else:
                pdf_source_files = pdf_chunks.get("source_documents", []) if isinstance(pdf_chunks, dict) else []
            
            pdf_source_files_used = [f for f in pdf_source_files if f in source_documents]

            # Combine Qdrant sources and PDF sources actually used
            all_sources = list(set(source_documents + pdf_source_files_used))

            #all_sources = list(set(source_documents + pdf_source_files))
            #all_sources = list(set(source_documents)) if source_documents else pdf_source_files
            

           
            # 7️⃣ Track token usage
            track_token_usage_and_store(conversation, cb)
            latency = time.time() - start_time
            BASE_URL = r"https://myui.sharepoint.com/sites/power-automate1/Shared Documents/General/Copilot/Case Study Details"
            #source_links = [{"name": doc, "url": BASE_URL+str("/")+doc} for doc in all_sources if doc != "No Documents Retrieved"]
            source_links = []
            for doc in all_sources:
                if doc != "No Documents Retrieved":
                    if doc in pdf_source_files_used:
                        # For uploaded PDFs, create a link to the Django backend for downloading/viewing the file
                        source_links.append({
                            "name": doc,
                            "url": f"https://sritharoon-sigma-llm.hf.space/api/download/{user.id}/{conversation_id}/{doc}"  # URL to Django download view
                        })
                    else:
                        # For external source documents, prepend BASE_URL
                        source_links.append({
                            "name": doc,
                            "url": f"https://sritharoon-sigma-llm.hf.space/api/download_source_doc/{doc}"  # URL to Django download view
                        })
            source_links_str = json.dumps(source_links)

            
            QueryLog.objects.create(
                conversation=conversation,
                prompt=prompt,
                response=content_only,
                sources=source_links_str,
                tokens_used=conversation.tokens_used,
                prompt_tokens=conversation.prompt_tokens,
                completion_tokens=conversation.completion_tokens,
                total_cost=conversation.total_cost,
                latency=latency
            )

            # 8️⃣ Return structured response
            return {
                "conversation_id": conversation_id,
                "response_text": content_only,
                "source_documents": source_links,
                "tokens_used": conversation.tokens_used,
                "prompt_tokens": conversation.prompt_tokens,
                "completion_tokens": conversation.completion_tokens,
                "total_cost": conversation.total_cost,
                "latency": latency,
            }

        except Exception as e:
            return {
                "conversation_id": conversation_id,
                "error": f"Agent error: {str(e)}"
            }