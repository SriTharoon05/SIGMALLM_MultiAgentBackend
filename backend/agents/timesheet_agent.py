import os
import json
from typing import TypedDict, Annotated, List
import operator
from langchain_openai import AzureChatOpenAI
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.graph import StateGraph, END

# Import your existing tools
from backend.tools import fetch_timesheet, select_project, log_hours, save_timesheet

# --- 1. Setup Model ---
llm = AzureChatOpenAI(
    azure_deployment="gpt-4o",
    azure_endpoint=os.getenv("azure_base_url"),
    api_key=os.getenv("azure_api_key"),
    api_version=os.getenv("azure_api_version"),
    temperature=0,
)

# --- 2. Define State ---
class TimesheetState(TypedDict):
    messages: Annotated[List[BaseMessage], operator.add]
    current_stage: str # 'init', 'project', 'log', 'submit', 'done'
    project_list_context: str

# --- 3. Define Nodes ---

def intent_router(state: TimesheetState):
    """
    Decides the flow based on User Intent + State.
    This fixes the 'stuck state' issue by looking at the actual text.
    """
    
    # 1. Get the stored stage (which might be stuck or missing)
    current_stage = state.get("current_stage", "init")
    
    # 2. SMART CHECK: Look at the User's Message
    messages = state["messages"]
    if messages and isinstance(messages[-1], BaseMessage):
        last_msg = messages[-1].content.lower()
        
        # --- Heuristic 1: Is the user logging hours? ---
        # Checks for day names AND numbers (e.g., "Monday - 9")
        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        has_day = any(day in last_msg for day in days)
        has_number = any(char.isdigit() for char in last_msg)
        
        if has_day and has_number:
            print("DEBUG: Router detected hours input -> Forcing 'log' stage")
            return "log"

        # --- Heuristic 2: Is the user selecting a project? ---
        # If we have a project list context but are stuck in 'init', force 'project'
        if state.get("project_list_context") and current_stage == "init":
             print("DEBUG: Router detected project context -> Forcing 'project' stage")
             return "project"

    # 3. Default: Trust the state (if heuristics didn't trigger)
    return current_stage

def init_node(state: TimesheetState, config):
    """Step 1: Check for Week Ending Date -> Fetch Timesheet"""
    messages = state["messages"]
    print("-------------------------messages:", messages)
    last_user_msg = messages[-1].content
    print("-------------------------last_user_msg:", last_user_msg)
    # --- Check: Did the user provide a date? ---
    check_prompt = f"""
    Analyze the user input: "{last_user_msg}"
    
    Task: Extract the specific date reference if present.
    
    CRITICAL OUTPUT RULES:
    1. If a date is found, convert it to MM/dd/yyyy format.
    2. Return ONLY the date string (e.g., 01/16/2026). 
    3. Do NOT include words like "The date is", "Extracted:", or any markdown formatting (no bold **).
    4. If NO date is found (e.g., input is just "fill timesheet"), return exactly: MISSING
    """
    
    extracted_date = llm.invoke(check_prompt).content.strip()
    print("-------------------------extracted_date:", extracted_date)
    if "MISSING" in extracted_date:
        # User didn't give a date. Ask for it and STAY in 'init' stage.
        return {
            "messages": [AIMessage(content="Sure! Please provide the **Week Ending Date** for the timesheet (e.g., 'Last Friday' or 'Oct 27').")],
            "current_stage": "init" 
        }

    # --- Date found. Fetch Data. ---
    result = fetch_timesheet.invoke({"week_ending": extracted_date}, config=config)
    
    if "Error" in result:
        # API Error (e.g., bad date format). Ask again.
        return {
            "messages": [AIMessage(content=f"{result} Please provide a valid Week Ending Date.")],
            "current_stage": "init" 
        }
    else:
        # Success: List projects is handled by the tool output. Move to next stage.
        # --- 3. FORMATTING USING PROMPT (The Change) ---
        # We ask the LLM to prettify the raw tool output
        format_prompt = f"""
        The following is the raw output from a database query:
        "{result}"

        Please rewrite this information to be clean and readable for the user:
        1. Start with the success message.
        2. List every project on a **new line** with a bullet point.
        3. **Bold** every project name.
        4. Add a blank line after the list.
        5. End exactly with: "Great! Now, which **Project** would you like to work on?"
        """
        
        formatted_msg = llm.invoke(format_prompt).content
        
        return {
            "messages": [AIMessage(content=formatted_msg)],
            "current_stage": "project",
            "project_list_context": result 
        }

def project_node(state: TimesheetState, config):
    """Step 2: Handle Project Selection with LLM Matching"""
    messages = state["messages"]
    print("-------------------------messages:", messages)   
    # 1. Get User Input ("power automate coe")
    last_user_msg = messages[-1].content
    print("-------------------------last_user_msg:", last_user_msg)
    # 2. Get the Project List from the PREVIOUS AI message
    # We look at [-2] because [-1] is the user, so [-2] is what the bot just said (the list)
    project_list_str = state.get("project_list_context", "")
    print("-------------------------project_list_str:", project_list_str)
    # 3. LLM Match Step
    # We ask the LLM to pick the exact string from the list based on user input
    matcher_prompt = f"""
    Context: The user needs to select a project from a specific list.
    
    1. HERE IS THE LIST OF AVAILABLE PROJECTS:
    \"""
    {project_list_str}
    \"""
    
    2. HERE IS WHAT THE USER TYPED:
    "{last_user_msg}"
    
    TASK:
    - Find the project from the list that best matches the user's input.
    - You must handle acronyms (e.g., "CoE" = "Center of Excellence") and partial matches.
    - Return ONLY the EXACT full project name string from the list without altering any spacing or formatting.
    - Do not add explanations.
    - If you cannot find a match, return 'NO_MATCH'.
    """
    
    # Invoke LLM to get the clean name
    print("-------------------------matcher_prompt:", matcher_prompt)
    full_project_name = llm.invoke(matcher_prompt).content.strip()
    print("-------------------------full_project_name:", full_project_name)
    # If LLM failed to match, we default to passing the raw user input 
    # (letting the tool handle the error)
    if "NO_MATCH" in full_project_name:
        target_name = last_user_msg
    else:
        target_name = full_project_name.replace('"', '') # Clean up quotes if LLM added them
    print("-------------------------target_name:", target_name)
    # 4. Call the Tool with the CLEAN Name
    result = select_project.invoke(target_name)

    if "Error" in result or "Multiple projects" in result:
        return {
            "messages": [AIMessage(content=result)],
            "current_stage": "project"
        }
    else:
        return {
            "messages": [AIMessage(content=f"{result}\n\nPlease provide the hours (e.g., 'Monday - 9 hours, Tuesday - 9 hours').")],
            "current_stage": "log"
        }

def log_node(state: TimesheetState, config):
    """Step 3: Handle Logging Hours"""
    messages = state["messages"]
    last_user_msg = messages[-1].content
    
    # Updated Prompt to handle "Monday - 9 hours" format
    extractor_prompt = f"""
    The user input describes hours worked: "{last_user_msg}"
    
    Extract the hours for each day mentioned.
    Input format examples: "Monday - 9 hours", "Mon: 9", "9 hours on Monday".
    
    Return STRICT JSON: {{"monday": 9, "tuesday": 9}}. 
    - Keys must be lowercase full day names.
    - Values must be numbers (float or int).
    - If no valid hours found, return 'INVALID'.
    """
    
    extraction = llm.invoke(extractor_prompt).content
    print("-------------------------extraction:", extraction)
    if "INVALID" in extraction:
         return {
            "messages": [AIMessage(content="I couldn't understand those hours. Please use the format: 'Monday - 9 hours'.")],
            "current_stage": "log"
        }

    try:
        # Parse JSON
        json_str = extraction.replace("```json", "").replace("```", "").strip()
        hours_dict = json.loads(json_str)
        
        # --- FIX IS HERE ---
        # Wrap the hours_dict in the expected argument name "day_hours"
        tool_input = {"day_hours": hours_dict}
        
        # Call Log Tool with correct wrapper
        result = log_hours.invoke(tool_input, config=config)
        
        return {
            "messages": [AIMessage(content=f"{result}\n\nDo you want to **SAVE** or **SUBMIT** this timesheet?")],
            "current_stage": "submit"
        }
    except Exception as e:
        return {
            "messages": [AIMessage(content=f"Error processing hours: {str(e)}. Please try again.")],
            "current_stage": "log"
        }

def submit_node(state: TimesheetState, config):
    """Step 4: Save or Submit"""
    messages = state["messages"]
    last_user_msg = messages[-1].content.lower()
    
    if "submit" in last_user_msg:
        action = "submit"
    elif "save" in last_user_msg:
        action = "save"
    else:
        # Ambiguous input. Ask again.
        return {
            "messages": [AIMessage(content="Please clarify: do you want to **Save** or **Submit**?")],
            "current_stage": "submit"
        }

    # Call Save/Submit Tool
    result = save_timesheet.invoke({"action": action}, config=config)
    
    return {
        "messages": [AIMessage(content=f"{result}\n\nTimesheet process complete!")],
        "current_stage": "done" 
    }

# --- 4. Build Graph ---
def get_timesheet_agent(checkpointer):
    workflow = StateGraph(TimesheetState)

    # Add Nodes
    workflow.add_node("init_node", init_node)
    workflow.add_node("project_node", project_node)
    workflow.add_node("log_node", log_node)
    workflow.add_node("submit_node", submit_node)

    # Set Entry Point based on 'current_stage'
    workflow.set_conditional_entry_point(
        intent_router,
        {
            "init": "init_node",
            "project": "project_node",
            "log": "log_node",
            "submit": "submit_node",
            "done": END
        }
    )

    # Define Edges: After each node runs, STOP and wait for user input (END)
    workflow.add_edge("init_node", END)
    workflow.add_edge("project_node", END)
    workflow.add_edge("log_node", END)
    workflow.add_edge("submit_node", END)

    return workflow.compile(checkpointer=checkpointer)