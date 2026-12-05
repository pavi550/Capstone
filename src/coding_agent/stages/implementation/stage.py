from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import StageExecutionError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.implementation import ImplementationInput, ImplementationOutput


class ImplementationStage(BaseSDLCStage[ImplementationInput, ImplementationOutput]):
    """Public stage entrypoint for real Code Implementation (owned by Implementation Team)."""

    stage_id = StageId.IMPLEMENTATION
    version = "1.0.0"
    variant = "default"
    input_model = ImplementationInput
    output_model = ImplementationOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(self, validated_input: ImplementationInput, context: ExecutionContext):
        validated_input.workspace.assert_writable_isolated()
        raise StageExecutionError(
            "Real Code Implementation agent is not yet connected. "
            "Use --mode mock or register a team implementation variant."
        )
