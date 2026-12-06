from coding_agent.core.enums import StageId

STAGE_DOWNSTREAM_GRAPH: dict[StageId, tuple[StageId, ...]] = {
    StageId.PLANNING: (
        StageId.REPOSITORY_CONTEXT,
        StageId.PLAN_VALIDATION,
        StageId.IMPLEMENTATION,
        StageId.TESTING,
        StageId.QUALITY,
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.REPOSITORY_CONTEXT: (
        StageId.PLAN_VALIDATION,
        StageId.IMPLEMENTATION,
        StageId.TESTING,
        StageId.QUALITY,
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.PLAN_VALIDATION: (
        StageId.IMPLEMENTATION,
        StageId.TESTING,
        StageId.QUALITY,
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.IMPLEMENTATION: (
        StageId.TESTING,
        StageId.QUALITY,
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.TESTING: (
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.QUALITY: (
        StageId.CODE_REVIEW,
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.CODE_REVIEW: (
        StageId.SCORING,
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.SCORING: (
        StageId.FINAL_APPROVAL,
        StageId.DELIVERY,
    ),
    StageId.FINAL_APPROVAL: (StageId.DELIVERY,),
    StageId.DELIVERY: (),
}


def downstream_stages_to_invalidate(stage_id: StageId) -> tuple[StageId, ...]:
    """Return ordered downstream stages invalidated when an upstream stage changes."""
    return STAGE_DOWNSTREAM_GRAPH.get(stage_id, ())
