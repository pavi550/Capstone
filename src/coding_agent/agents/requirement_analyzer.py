from coding_agent.llm.provider import get_structured_llm
from coding_agent.schemas.planning import (
    RequirementAnalysis,
    RequirementInput,
)


def analyze_requirement(
    requirement: RequirementInput,
) -> RequirementAnalysis:

    structured_llm = get_structured_llm(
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

Testing Criteria:
{requirement.testing_criteria}

Identify:
- Business and technical intent
- Functional requirements
- Non-functional requirements
- Missing or ambiguous information
- Assumptions
- Questions for the product owner
- Testing requirements
- Gaps between acceptance criteria and testing criteria

Rules:
- Do not invent missing requirements.
- Clearly separate assumptions from facts.
- Do not generate implementation code.
- Preserve the meaning of the acceptance criteria.
- Preserve the meaning of the testing criteria.
- Populate testing_requirements using the supplied testing criteria.
- Identify missing testing coverage under testing_gaps.
- Map testing requirements to the acceptance criteria.
- Include unresolved testing questions under clarification_questions.
- Treat additional proposed tests as suggestions, not confirmed requirements.
- Do not generate test code at this stage.
- If testing criteria are empty, identify relevant testing gaps.
"""

    return structured_llm.invoke(prompt)
