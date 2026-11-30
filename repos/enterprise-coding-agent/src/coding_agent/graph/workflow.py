from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from coding_agent.graph.state import AgentState
from coding_agent.llm.provider import get_llm


def plan(state: AgentState) -> dict:
    response = get_llm().invoke(
        "Create a concise implementation plan (no code) for: " + state["requirement"]
    )
    return {"plan": str(response.content)}


def assess_risk(state: AgentState) -> dict:
    # Conservative placeholder: all proposed changes require human approval.
    return {"risk": "HIGH: manual approval required (MVP default)"}


def approval(state: AgentState) -> dict:
    decision = interrupt(
        {"plan": state["plan"], "risk": state["risk"], "question": "Approve this plan?"}
    )
    return {"approved": bool(decision.get("approved", False))}


def execute(state: AgentState) -> dict:
    return {"result": "SIMULATION ONLY: approved plan; no files changed"}


def reject(state: AgentState) -> dict:
    return {"result": "Rejected by human reviewer; no files changed"}


def route(state: AgentState) -> str:
    return "execute" if state.get("approved") else "reject"


builder = StateGraph(AgentState)
builder.add_node("plan", plan)
builder.add_node("risk", assess_risk)
builder.add_node("approval", approval)
builder.add_node("execute", execute)
builder.add_node("reject", reject)
builder.add_edge(START, "plan")
builder.add_edge("plan", "risk")
builder.add_edge("risk", "approval")
builder.add_conditional_edges("approval", route, {"execute": "execute", "reject": "reject"})
builder.add_edge("execute", END)
builder.add_edge("reject", END)
graph = builder.compile(checkpointer=InMemorySaver())
