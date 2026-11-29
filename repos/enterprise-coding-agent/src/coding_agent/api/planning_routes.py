
import time
from fastapi import APIRouter

from coding_agent.schemas.planning import (
    RequirementInput,
    PlanningResult,
    ExecutionMetrics,
)
from coding_agent.graph.planning_workflow import (
    planning_graph,
)

router = APIRouter(prefix="/planning", tags=["Planning"])


@router.post("/from-text", response_model=PlanningResult)
def generate_plan(requirement: RequirementInput):
    start = time.perf_counter()
    result = planning_graph.invoke({
        "requirement": requirement
    })
    total_duration = time.perf_counter() - start
    node_metrics = result.get("execution_metrics", {})

    metrics = ExecutionMetrics(
        total_execution_seconds=round(total_duration, 3),
        requirement_analysis_seconds=node_metrics.get(
            "requirement_analysis_seconds", 0.0
        ),
        task_breakdown_seconds=node_metrics.get(
            "task_breakdown_seconds", 0.0
        ),
        implementation_planning_seconds=node_metrics.get(
            "implementation_planning_seconds", 0.0
        ),
    )

    return PlanningResult(
        requirement=result["requirement"],
        analysis=result["analysis"],
        breakdown=result["breakdown"],
        plan=result["plan"],
        #execution_metrics=metrics,
        # Converting Pydantic model to dictionary
        execution_metrics=metrics.model_dump(),
    )
