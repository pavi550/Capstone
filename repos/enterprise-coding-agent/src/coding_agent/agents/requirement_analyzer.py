
from langchain_ollama import ChatOllama
from coding_agent.schemas.planning import (
    RequirementInput,
    RequirementAnalysis,
)


def analyze_requirement(
    requirement: RequirementInput,
) -> RequirementAnalysis:

    llm = ChatOllama(
        model="qwen2.5-coder:7b",
        temperature=0,
    )

    structured_llm = llm.with_structured_output(
        RequirementAnalysis,
        method="json_schema",
    )

    prompt = f"""
You are a senior enterprise software architect.

Analyze the following software requirement.

Title:
{requirement.title}

Description:
{requirement.description}

Acceptance Criteria:
{requirement.acceptance_criteria}

Identify:
- Business and technical intent
- Functional requirements
- Non-functional requirements
- Missing or ambiguous information
- Assumptions
- Questions for the product owner

Rules:
- Do not invent missing requirements.
- Clearly separate assumptions from facts.
- Do not generate implementation code.
- Preserve the meaning of the acceptance criteria.
"""

    return structured_llm.invoke(prompt)
