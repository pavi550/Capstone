from functools import lru_cache

from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.stage_registry import StageRegistration, StageRegistry
from coding_agent.schemas.implementation import (
    IMPLEMENTATION_SCHEMA_VERSION,
    ImplementationInput,
    ImplementationOutput,
)
from coding_agent.schemas.quality import QUALITY_SCHEMA_VERSION, QualityInput, QualityOutput
from coding_agent.schemas.review import REVIEW_SCHEMA_VERSION, CodeReviewInput, CodeReviewOutput
from coding_agent.schemas.scoring import SCORING_SCHEMA_VERSION, ScoringInput, ScoringOutput
from coding_agent.schemas.testing import TESTING_SCHEMA_VERSION, TestingInput, TestingOutput
from coding_agent.schemas.workflow import (
    WORKFLOW_SCHEMA_VERSION,
    DeliveryInput,
    DeliveryOutput,
    FinalApprovalInput,
    FinalApprovalOutput,
    PlanningStageInput,
    PlanningStageOutput,
    PlanValidationInput,
    PlanValidationOutput,
    RepositoryContextInput,
    RepositoryContextOutput,
)
from coding_agent.stages.code_review import CodeReviewStage, MockCodeReviewStage
from coding_agent.stages.delivery import DeliveryStage, MockDeliveryStage
from coding_agent.stages.final_approval import FinalApprovalStage, MockFinalApprovalStage
from coding_agent.stages.implementation import ImplementationStage, MockImplementationStage
from coding_agent.stages.plan_validation import MockPlanValidationStage, PlanValidationStage
from coding_agent.stages.planning import MockPlanningStage, PlanningStage
from coding_agent.stages.quality import MockQualityStage, QualityStage
from coding_agent.stages.repository_context import (
    MockRepositoryContextStage,
    RepositoryContextStage,
)
from coding_agent.stages.scoring import MockScoringStage, ScoringStage
from coding_agent.stages.testing import MockTestingStage, TestingStage


def build_default_registry() -> StageRegistry:
    """Build the default stage registry containing all 10 SDLC stages and benchmark variants."""
    registry = StageRegistry()

    registry.register(
        StageRegistration(
            stage_id=StageId.PLANNING,
            variant="default",
            description="Requirement analysis, task breakdown, and implementation planning.",
            owner_team="planning-team",
            input_model=PlanningStageInput,
            output_model=PlanningStageOutput,
            output_schema_version=WORKFLOW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(),
            real_factory=PlanningStage,
            mock_factory=MockPlanningStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.REPOSITORY_CONTEXT,
            variant="default",
            description="Target repository discovery, static knowledge base, and GitHub sync context.",
            owner_team="repository-context-team",
            input_model=RepositoryContextInput,
            output_model=RepositoryContextOutput,
            output_schema_version=WORKFLOW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.PLANNING,),
            real_factory=RepositoryContextStage,
            mock_factory=MockRepositoryContextStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.PLAN_VALIDATION,
            variant="default",
            description="Repository-aware plan validation and implementation authorization guard.",
            owner_team="platform-team",
            input_model=PlanValidationInput,
            output_model=PlanValidationOutput,
            output_schema_version=WORKFLOW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.PLANNING, StageId.REPOSITORY_CONTEXT),
            real_factory=PlanValidationStage,
            mock_factory=MockPlanValidationStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.IMPLEMENTATION,
            variant="default",
            description="Isolated-workspace code implementation producing a unified diff artifact.",
            owner_team="implementation-team",
            input_model=ImplementationInput,
            output_model=ImplementationOutput,
            output_schema_version=IMPLEMENTATION_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.PLAN_VALIDATION,),
            real_factory=ImplementationStage,
            mock_factory=MockImplementationStage,
        )
    )
    for impl_variant in ("implementation_single_llm", "implementation_multi_llm"):
        registry.register(
            StageRegistration(
                stage_id=StageId.IMPLEMENTATION,
                variant=impl_variant,
                description=f"Benchmark variant '{impl_variant}' for code implementation.",
                owner_team="implementation-team",
                input_model=ImplementationInput,
                output_model=ImplementationOutput,
                output_schema_version=IMPLEMENTATION_SCHEMA_VERSION,
                supported_modes=(ExecutionMode.MOCK,),
                dependencies=(StageId.PLAN_VALIDATION,),
                mock_factory=lambda v=impl_variant: MockImplementationStage(variant=v),
            )
        )

    registry.register(
        StageRegistration(
            stage_id=StageId.TESTING,
            variant="default",
            description="Automated test generation and execution (JUnit/Surefire/Failsafe/JaCoCo).",
            owner_team="testing-team",
            input_model=TestingInput,
            output_model=TestingOutput,
            output_schema_version=TESTING_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.IMPLEMENTATION,),
            real_factory=TestingStage,
            mock_factory=MockTestingStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.QUALITY,
            variant="default",
            description="Static analysis and security scanning (SonarQube/Checkstyle/PMD/SpotBugs/OWASP).",
            owner_team="quality-security-team",
            input_model=QualityInput,
            output_model=QualityOutput,
            output_schema_version=QUALITY_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.IMPLEMENTATION,),
            real_factory=QualityStage,
            mock_factory=MockQualityStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.CODE_REVIEW,
            variant="default",
            description="Multi-LLM ensemble code review (GPT, Claude, Gemini) with critical-security preservation.",
            owner_team="ensemble-review-team",
            input_model=CodeReviewInput,
            output_model=CodeReviewOutput,
            output_schema_version=REVIEW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.IMPLEMENTATION, StageId.TESTING, StageId.QUALITY),
            real_factory=CodeReviewStage,
            mock_factory=MockCodeReviewStage,
        )
    )
    for rev_variant, strat in (
        ("review_single_llm", "independent_parallel"),
        ("review_ensemble", "majority_vote"),
        ("review_weighted_consensus", "weighted_vote"),
    ):
        registry.register(
            StageRegistration(
                stage_id=StageId.CODE_REVIEW,
                variant=rev_variant,
                description=f"Benchmark variant '{rev_variant}' using '{strat}' aggregation.",
                owner_team="ensemble-review-team",
                input_model=CodeReviewInput,
                output_model=CodeReviewOutput,
                output_schema_version=REVIEW_SCHEMA_VERSION,
                supported_modes=(ExecutionMode.MOCK,),
                dependencies=(StageId.IMPLEMENTATION, StageId.TESTING, StageId.QUALITY),
                mock_factory=lambda v=rev_variant, s=strat: MockCodeReviewStage(
                    variant=v, strategy=s
                ),
            )
        )

    registry.register(
        StageRegistration(
            stage_id=StageId.SCORING,
            variant="default",
            description="Configurable deterministic weighted scoring and hard quality gates.",
            owner_team="scoring-benchmark-team",
            input_model=ScoringInput,
            output_model=ScoringOutput,
            output_schema_version=SCORING_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(
                StageId.IMPLEMENTATION,
                StageId.TESTING,
                StageId.QUALITY,
                StageId.CODE_REVIEW,
            ),
            real_factory=ScoringStage,
            mock_factory=MockScoringStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.FINAL_APPROVAL,
            variant="default",
            description="Final human governance gate before repository delivery.",
            owner_team="platform-team",
            input_model=FinalApprovalInput,
            output_model=FinalApprovalOutput,
            output_schema_version=WORKFLOW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.SCORING,),
            real_factory=FinalApprovalStage,
            mock_factory=MockFinalApprovalStage,
        )
    )
    registry.register(
        StageRegistration(
            stage_id=StageId.DELIVERY,
            variant="default",
            description="Guarded GitHub PR & Jira delivery (no-op in mock mode).",
            owner_team="platform-team",
            input_model=DeliveryInput,
            output_model=DeliveryOutput,
            output_schema_version=WORKFLOW_SCHEMA_VERSION,
            supported_modes=(ExecutionMode.MOCK, ExecutionMode.REAL, ExecutionMode.BENCHMARK),
            dependencies=(StageId.FINAL_APPROVAL,),
            real_factory=DeliveryStage,
            mock_factory=MockDeliveryStage,
        )
    )
    return registry


@lru_cache(maxsize=1)
def get_default_registry() -> StageRegistry:
    return build_default_registry()
