
from typing import TypedDict

from langgraph.graph import StateGraph, START, END

from coding_agent.schemas.planning import (
    RequirementInput,
    RequirementAnalysis,
    TaskBreakdown,
    ImplementationPlan,
)
from coding_agent.agents.requirement_analyzer import (
    analyze_requirement,
)
from coding_agent.agents.implementation_planner import (
    break_down_requirement,
    generate_implementation_plan,
)

import time

class PlanningState(TypedDict, total=False):
    requirement: RequirementInput
    analysis: RequirementAnalysis
    breakdown: TaskBreakdown
    plan: ImplementationPlan
    execution_metrics: dict[str, float]

def requirement_node(state: PlanningState):
    start = time.perf_counter()

    analysis = analyze_requirement(state["requirement"])

    duration = time.perf_counter() - start

    return {
        "analysis": analysis,
        "execution_metrics": {
            **state.get("execution_metrics", {}),
            "requirement_analysis_seconds": round(duration, 3),
        },
    }


def breakdown_node(state: PlanningState):
    start = time.perf_counter()
    breakdown = break_down_requirement(state["analysis"])
    duration = time.perf_counter() - start
    return {
        "breakdown": breakdown,
        "execution_metrics": {
            **state.get("execution_metrics", {}),
            "task_breakdown_seconds": round(duration, 3),
        },
    }


def planning_node(state: PlanningState):
    start = time.perf_counter()
    plan = generate_implementation_plan(
        state["analysis"],
        state["breakdown"],
    )
    duration = time.perf_counter() - start
    return {
        "plan": plan,
        "execution_metrics": {
            **state.get("execution_metrics", {}),
            "implementation_planning_seconds": round(duration, 3),
        },
    }


def create_planning_graph():
    builder = StateGraph(PlanningState)

    builder.add_node("analyze", requirement_node)
    builder.add_node("breakdown", breakdown_node)
    builder.add_node("plan", planning_node)

    builder.add_edge(START, "analyze")
    builder.add_edge("analyze", "breakdown")
    builder.add_edge("breakdown", "plan")
    builder.add_edge("plan", END)

    return builder.compile()


planning_graph = create_planning_graph()
