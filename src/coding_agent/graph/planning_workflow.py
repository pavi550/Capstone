import time
from datetime import UTC, datetime
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from coding_agent.agents.implementation_planner import (
    break_down_requirement,
    generate_implementation_plan,
)
from coding_agent.agents.requirement_analyzer import (
    analyze_requirement,
)
from coding_agent.knowledge.context_service import (
    RepositoryContextBundle,
    build_repository_context_bundle,
    format_repository_context_for_prompt,
)
from coding_agent.schemas.planning import (
    ApprovalRequest,
    ApprovalState,
    ImplementationPlan,
    JiraTicketRef,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


class PlanningState(TypedDict, total=False):
    requirement: RequirementInput
    analysis: RequirementAnalysis
    repository_context: RepositoryContextBundle | None
    refresh_github: bool
    breakdown: TaskBreakdown
    plan: ImplementationPlan
    execution_metrics: dict[str, float]
    approval: ApprovalState
    jira_ticket: JiraTicketRef | None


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


def repository_context_node(state: PlanningState):
    start = time.perf_counter()
    bundle = build_repository_context_bundle(
        state["requirement"],
        refresh_github=bool(state.get("refresh_github", False)),
    )
    duration = time.perf_counter() - start
    return {
        "repository_context": bundle,
        "execution_metrics": {
            **state.get("execution_metrics", {}),
            "repository_context_seconds": round(duration, 3),
        },
    }


def breakdown_node(state: PlanningState):
    start = time.perf_counter()
    repo_prompt = format_repository_context_for_prompt(state.get("repository_context"))
    breakdown = break_down_requirement(
        state["analysis"],
        repository_context=repo_prompt,
    )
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
    repo_prompt = format_repository_context_for_prompt(state.get("repository_context"))
    plan = generate_implementation_plan(
        state["analysis"],
        state["breakdown"],
        repository_context=repo_prompt,
    )
    duration = time.perf_counter() - start
    return {
        "plan": plan,
        "execution_metrics": {
            **state.get("execution_metrics", {}),
            "implementation_planning_seconds": round(duration, 3),
        },
    }


def prepare_approval_node(state: PlanningState):
    previous = state.get("approval", ApprovalState())

    return {
        "approval": ApprovalState(
            status="pending",
            requested_at=datetime.now(UTC).isoformat(),
            revision_count=previous.revision_count,
        )
    }


def human_approval_node(state: PlanningState):
    approval = state["approval"]

    response = interrupt({
        "question": "Do you approve this implementation plan?",
        "requirement": state["requirement"].model_dump(mode="json"),
        "plan": state["plan"].model_dump(mode="json"),
        "approval": approval.model_dump(mode="json"),
        "allowed_decisions": [
            "approve",
            "reject",
            "revise",
        ],
    })

    decision = ApprovalRequest.model_validate(response)

    status_mapping = {
        "approve": "approved",
        "reject": "rejected",
        "revise": "revision_requested",
    }

    return {
        "approval": ApprovalState(
            status=status_mapping[decision.decision],
            feedback=decision.feedback,
            reviewer=decision.reviewer,
            requested_at=approval.requested_at,
            decided_at=datetime.now(UTC).isoformat(),
            revision_count=(
                approval.revision_count
                + int(decision.decision == "revise")
            ),
        )
    }


def route_approval(state: PlanningState) -> str:
    status = state["approval"].status

    if status == "approved":
        return "approved"

    if status == "revision_requested":
        return "revise"

    return "rejected"


def create_planning_graph():
    builder = StateGraph(PlanningState)

    builder.add_node("analyze", requirement_node)
    builder.add_node("repository_context", repository_context_node)
    builder.add_node("breakdown", breakdown_node)
    builder.add_node("plan", planning_node)
    builder.add_node("prepare_approval", prepare_approval_node)
    builder.add_node("human_approval", human_approval_node)

    builder.add_edge(START, "analyze")
    builder.add_edge("analyze", "repository_context")
    builder.add_edge("repository_context", "breakdown")
    builder.add_edge("breakdown", "plan")
    builder.add_edge("plan", "prepare_approval")
    builder.add_edge("prepare_approval", "human_approval")

    builder.add_conditional_edges(
        "human_approval",
        route_approval,
        {
            "approved": END,
            "rejected": END,
            "revise": END,
        },
    )

    return builder.compile(checkpointer=checkpointer)


checkpointer = InMemorySaver()
planning_graph = create_planning_graph()
