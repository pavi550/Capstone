
from langchain_ollama import ChatOllama

from coding_agent.schemas.planning import (
    RequirementAnalysis,
    TaskBreakdown,
    ImplementationPlan,
)


def get_llm():
    return ChatOllama(
        model="qwen2.5-coder:7b",
        temperature=0,
    )


def break_down_requirement(
    analysis: RequirementAnalysis,
) -> TaskBreakdown:

    llm = get_llm().with_structured_output(
        TaskBreakdown,
        method="json_schema",
    )

    prompt = f"""
You are an enterprise software development lead.

Break down the following requirement analysis
into logical implementation tasks.

Requirement Analysis:
{analysis.model_dump_json(indent=2)}

Rules:
- Each task must have a unique task_id.
- Define task dependencies using task_id.
- Do not invent existing source files or services.
- Keep tasks independently testable where possible.
- Include testing and security work where relevant.
"""

    return llm.invoke(prompt)


def generate_implementation_plan(
    analysis: RequirementAnalysis,
    breakdown: TaskBreakdown,
) -> ImplementationPlan:

    llm = get_llm().with_structured_output(
        ImplementationPlan,
        method="json_schema",
    )

    prompt = f"""
You are a principal software architect.

Generate an implementation plan from the following
requirement analysis and task breakdown.

Analysis:
{analysis.model_dump_json(indent=2)}

Tasks:
{breakdown.model_dump_json(indent=2)}

Include:
- Technical approach
- Proposed architecture or component changes
- Ordered implementation steps
- Testing strategy
- Security considerations
- Technical risks

Rules:
- Do not generate source code.
- Do not assume knowledge of an existing repository.
- Mark unsupported technical decisions as provisional.
- Ensure that implementation steps address the requirements.
"""

    return llm.invoke(prompt)
