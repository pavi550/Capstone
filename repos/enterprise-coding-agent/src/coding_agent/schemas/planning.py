
from pydantic import BaseModel, Field


class RequirementInput(BaseModel):
    title: str
    description: str
    acceptance_criteria: list[str] = Field(default_factory=list)


class RequirementAnalysis(BaseModel):
    summary: str
    functional_requirements: list[str]
    non_functional_requirements: list[str]
    ambiguities: list[str]
    assumptions: list[str]
    clarification_questions: list[str]


class DevelopmentTask(BaseModel):
    task_id: str
    title: str
    description: str
    dependencies: list[str] = Field(default_factory=list)


class TaskBreakdown(BaseModel):
    tasks: list[DevelopmentTask]


class ImplementationPlan(BaseModel):
    technical_approach: str
    architecture_changes: list[str]
    implementation_steps: list[str]
    testing_strategy: list[str]
    security_considerations: list[str]
    risks: list[str]

class ExecutionMetrics(BaseModel):
    total_execution_seconds: float
    requirement_analysis_seconds: float
    task_breakdown_seconds: float
    implementation_planning_seconds: float
    
class PlanningResult(BaseModel):
    requirement: RequirementInput
    analysis: RequirementAnalysis
    breakdown: TaskBreakdown
    plan: ImplementationPlan
    execution_metrics: ExecutionMetrics

class ExecutionMetrics(BaseModel):
    total_execution_seconds: float
    requirement_analysis_seconds: float
    task_breakdown_seconds: float
    implementation_planning_seconds: float