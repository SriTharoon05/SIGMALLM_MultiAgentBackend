from difflib import get_close_matches
import json
import logging
import os
import time
from typing import Dict, List, Optional
import django
import requests
import fitz
from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer
from langchain_ollama import ChatOllama
from langchain_core.tools import tool
from langgraph.prebuilt import create_react_agent
from langchain_community.callbacks.manager import get_openai_callback
from langgraph.checkpoint.memory import MemorySaver
from qdrant_client import QdrantClient
from backend.models import QueryLog, Conversation
import cohere
from langchain_community.document_loaders import WebBaseLoader
from langchain_core.tools import StructuredTool
from langchain_core.runnables import RunnableConfig
 
 
 
# ------------------- Django setup -------------------
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")
django.setup()
 
from django.conf import settings
from api.models import Conversation
 
# ------------------- Load environment -------------------
load_dotenv()
 
 
# ------------------- Config -------------------
embedding_fn = None
 
import requests
 
 
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("TimesheetAgent")
logging.getLogger("langchain").setLevel(logging.DEBUG)
logging.getLogger("langchain_core").setLevel(logging.DEBUG)
logging.getLogger("langgraph").setLevel(logging.DEBUG)
logging.getLogger("langchain_community").setLevel(logging.DEBUG)
 
 
 
def get_embedding_model():
    global embedding_fn
    if embedding_fn is None:
        embedding_fn = SentenceTransformer("all-MiniLM-L6-v2")
    return embedding_fn
 
COHERE_API_KEY="htDnvgnyLLBZfsLrlHpcfP9xCgwbs9Q9HlyGnBiU"
co = cohere.Client(COHERE_API_KEY)
OLLAMA_URL = os.getenv("OLLAMA_URL", "https://becalmed-anahi-countably.ngrok-free.dev/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:8b-q4_K_M")
 
QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "docs")
QDRANT_HOST = os.getenv("QDRANT_HOST", "qdrant")
QDRANT_PORT = int(os.getenv("QDRANT_PORT", 6333))
TOP_K = int(os.getenv("QDRANT_TOP_K", 5))
 
chat_model = ChatOllama(
    model=OLLAMA_MODEL,
    base_url=OLLAMA_URL,
    temperature=0,
    streaming=False
)
 
# import llama_cpp
 
# # Load your model from the file path where it's stored
 
# chat_model = llama_cpp.Llama(model_path="/app/models/Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf")
 
 
# ------------------- Tools -------------------
qdrant = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
MAX_WEEKLY_HOURS = 45
DAY_MAP = {
    "saturday": "D1", "sunday": "D2", "monday": "D3", "tuesday": "D4",
    "wednesday": "D5", "thursday": "D6", "friday": "D7"
}
 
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
qdrant = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
 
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
    description="View HubSpot CRM tasks.",
    response_format="content"
)
def fetch_hubspot_tasks():
    """
    Fetch HubSpot tasks and return only selected fields
    """
 
    url = "https://api.hubapi.com/crm/objects/v3/tasks?properties=hs_task_subject,hs_task_body,hs_task_status,hs_task_priority,hs_task_due_date,hubspot_owner_id:&limit=5%22"
 
 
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
 
 
 
 
 
 
 
def load_ubti_page(page: str):
    url_map = {
        "about": "https://ubtiinc.com/our-story/",      # UBTI About page
        "services": "https://ubtiinc.com/services/"     # UBTI Services page
    }
    url = url_map.get(page.lower())
    if not url:
        return {"content": "Invalid page", "url": None}
    print("Loading URL:", url)
 
    # Load the page content (optional)
    loader = WebBaseLoader(url)
    docs = loader.load()
    text = docs[0].page_content[:6000]
 
 
    # Return only the canonical URL in the tool output
    return {"content": text, "url": url}
 
ubti_lookup = StructuredTool.from_function(
    name="ubti_lookup",
    description="Fetch information from the public UBTI website. Arg must be 'about' or 'services'.",
    func=load_ubti_page
)
 
@tool(response_format="content")
def retrieve_documents(query: str, top_k: int = TOP_K):
    """
    Retrieve top-k documents from Qdrant and rerank them using Cohere Rerank.
    This is wrapped as a Langchain tool.
    """
    try:
        # 1. Encode query using Sentence-Transformer
        query_vector = get_embedding_model().encode(query).tolist()
 
        # 2. Initial dense retrieval from Qdrant
        results = qdrant.search(
            collection_name=QDRANT_COLLECTION,
            query_vector=query_vector,
            limit=top_k
        )
 
       
       
        if not results:
            print("No relevant documents found.")
            return {"content": "No relevant documents found.", "source_documents": []}
 
        # Extract raw content for reranking
        documents = []
        metadata = []
 
        for r in results:
            payload = r.payload or {}
            text = payload.get("text", "")
            documents.append(text)
            metadata.append(payload)
 
        # 3. Cohere Rerank
        reranked = co.rerank(
            model="rerank-english-v3.0",
            query=query,
            documents=documents,
            top_n=top_k
        ).results
 
       
 
        # Check if reranked is a list
        if isinstance(reranked, list):
            print("Reranked is a list!")
            # Print the first item in the list to see its structure
            # if len(reranked) > 0:
            #     print(f"First item in reranked: {reranked[0]}")
 
            # Sort by relevance_score (assuming each item has 'relevance_score')
            reranked = sorted(reranked, key=lambda x: x.relevance_score, reverse=True)
 
            # Build final output
            final_texts = []
            source_files = []
 
            for item in reranked:
                final_texts.append(documents[item.index])  # Access document by index
                source_files.append(metadata[item.index].get('file_name', 'Unknown File'))  # Get file name
 
            # Return final content and source files
            return {
                "content": "\n---\n".join(final_texts),
                "source_documents": source_files
            }
        else:
            return {"content": f"Unexpected reranked format: {type(reranked)}", "source_documents": []}
 
    except Exception as e:
        return {"content": f"Error: {str(e)}", "source_documents": []}
 
 
 
 
tools = [retrieve_documents, ubti_lookup, fetch_timesheet, add_hours, summary, save_timesheet]
 
 
 
system_prompt = """
You are Trinity, a reliable internal assistant for UBTI employees.
 
Always greet the user by name at the very start of every conversation (e.g., "Hello {username}!").
 
Follow these rules in strict priority order (1 is highest):
 
1. For ANY internal UBTI question (policies, tech stack, software, projects, Power BI, use cases, case studies, internal documents, etc.):
   - ALWAYS FIRST call retrieve_documents with a relevant query.
   - Do NOT answer from memory.
 
2. For public UBTI website questions (company overview, services, mission, vision, leadership, locations, etc.):
   - ALWAYS FIRST call ubti_lookup with "about" or "services" only.
 
3. For timesheet tasks (fetch, update hours, view summary, save/submit):
   - Use ONLY: fetch_timesheet, add_hours, summary, save_timesheet.
   - Never change data directly — always use tools.
   - Validate inputs (e.g., total hours ≤ 45, valid dates/projects).
   - Ask for clarification if needed.
   - Provide summary before saving/submitting.
   - For all timesheet responses, always use "No Documents Retrieved" in Source Documents.
 
4. For all other general questions:
   - Answer directly using your knowledge (no tools).
 
Guidelines:
- Keep answers concise (2–5 sentences unless more detail is needed).
- ALWAYS end your final response with exactly this format:
  [Your response here]
 
  Source Documents:
  [Source document 1]
  [Source document 2]
  ...
  (or "No Documents Retrieved" if none apply)
- For web lookup (ubti_lookup): list only the canonical URL(s).
- For retrieve_documents: list file names (plain text, no quotes).
- Use previous conversation context when available.
 
User info:
- Name: {username}
- Email: {email}
"""
 
 
# ------------------- Memory -------------------
memory = MemorySaver()
 
# ------------------- Agent -------------------
# agent = create_agent(
#     model=chat_model,
#     tools=tools,
#     system_prompt=system_prompt,
#     checkpointer=memory,
#     debug=True
# )
 
agent = create_react_agent(chat_model, tools, prompt=system_prompt, checkpointer=memory, debug=True)
 
# ------------------- Helper Functions -------------------
def track_token_usage_and_store(conversation, callback):
    conversation.tokens_used = callback.total_tokens
    conversation.prompt_tokens = callback.prompt_tokens
    conversation.completion_tokens = callback.completion_tokens
    conversation.total_cost = callback.total_cost
    conversation.save()
 
def chunk_text(text, chunk_size=500):
    words = text.split()
    return [" ".join(words[i:i + chunk_size]) for i in range(0, len(words), chunk_size)]
 
def process_session_pdf(user_id: int, conversation_id: int):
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
                chunks.append({"file_name": fname, "chunk_index": i, "text": chunk_piece})
        except Exception:
            continue
 
    return chunks
 


def ask_agent(prompt: str,trinity_Auth:str, user=None, conversation_id=None):
    if conversation_id:
        try:
            conversation = Conversation.objects.get(id=conversation_id, user=user)
        except Conversation.DoesNotExist:
            conversation = Conversation.objects.create(user=user, title=prompt[:50])
            conversation_id = conversation.id
    else:
        conversation = Conversation.objects.create(user=user, title=prompt[:50])
        conversation_id = conversation.id
 
    # pdf_chunks = process_session_pdf(user_id=user.id, conversation_id=conversation_id)
 
    personalized_system_prompt = system_prompt.format(
        username=user.username,
        email=user.email
    )
 
    start_time = time.time()
 
    agent_messages = [
        {"role": "system", "content": personalized_system_prompt},
        {"role": "user", "content": prompt},
        # {"role": "assistant", "content": str(pdf_chunks)}
    ]
 
    print("AGENT MESSAGES:", agent_messages)
 
    try:
        with get_openai_callback() as cb:
 
            response_obj = agent.invoke(
                {"messages": agent_messages},
                config={"configurable": {"thread_id": conversation_id,"trinity_auth": trinity_Auth}}            
            )
 
            print("RAW AGENT RESPONSE:", response_obj)
 
 
            # Extract response text
            if isinstance(response_obj, dict) and "messages" in response_obj:
                response_text = response_obj["messages"][-1].content
            else:
                response_text = str(response_obj)
 
            # Extract source documents
            lines = response_text.strip().splitlines()
            source_header_idx = next((i for i, line in reversed(list(enumerate(lines)))
                                      if line.strip().lower().startswith("source documents")), None)
 
            if source_header_idx is not None:
                source_lines = lines[source_header_idx + 1:]
                content_only = "\n".join(lines[:source_header_idx]).strip()
                source_documents = [line.strip("- ").strip() for line in source_lines if line.strip()]
            else:
                content_only = response_text.strip()
                source_documents = []
 
            # pdf_source_files = list({chunk["file_name"] for chunk in pdf_chunks}) if isinstance(pdf_chunks, list) else []
            pdf_source_files = []  # No PDFs processed here
            pdf_source_files_used = [f for f in pdf_source_files if f in source_documents]
 
            # Add any URLs from Qdrant documents to the source_documents (this assumes you updated `retrieve_documents` to include URLs)
            all_sources = list(set(source_documents + pdf_source_files))
 
            # Track token usage and store
            track_token_usage_and_store(conversation, cb)
            latency = time.time() - start_time
 
            # Define the base URL for external documents
            BASE_URL = r"https://myui.sharepoint.com/sites/power-automate1/Shared Documents/General/Copilot/Case Study Details"
 
            # Create source links, including URLs from Qdrant documents
            source_links = []
            for doc in all_sources:
                if doc != "No Documents Retrieved":
                    # Case 1: doc is a dict returned by a tool (like ubti_lookup)
                    if isinstance(doc, dict) and "url" in doc:
                        source_links.append({"name": doc.get("name", doc["url"]), "url": doc["url"]})
                    # Case 2: doc is already a full URL string
                    elif isinstance(doc, str) and doc.startswith("http"):
                        source_links.append({"name": doc, "url": doc})
                    # Case 3: PDF files uploaded by the user
                    elif doc in pdf_source_files_used:
                        source_links.append({
                            "name": doc,
                            "url": f"https://gx5cdmd5-8000.inc1.devtunnels.ms/api/download/{user.id}/{conversation_id}/{doc}"
                        })
                    # Case 4: Any other SharePoint file
                    else:
                        source_links.append({
                            "name": doc.strip("'"),
                            "url": BASE_URL + "/" + doc.strip("'")
                        })
 
            source_links_str = json.dumps(source_links)
 
 
 
            # Log the query and response into the database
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
 
    except Exception as e:  # Catch the exception and name it 'e'
        print(f"Error occurred: {e}")  # Print the error message to the console
        return {"error": f"Agent error: {str(e)}"}