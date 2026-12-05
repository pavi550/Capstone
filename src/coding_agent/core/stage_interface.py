import asyncio
import inspect
import time
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Generic, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ValidationError

from coding_agent.core.contracts import ArtifactReference, StageReadiness, StageResult
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId, StageStatus
from coding_agent.core.errors import StageExecutionError, StageValidationError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics

TInput = TypeVar("TInput", bound=BaseModel)
TOutput = TypeVar("TOutput", bound=BaseModel)


@runtime_checkable
class SDLCStage(Protocol[TInput, TOutput]):
    stage_id: StageId
    version: str
    variant: str
    input_model: type[TInput]
    output_model: type[TOutput]
    output_schema_version: str
    supported_modes: tuple[ExecutionMode, ...]

    def validate_input(self, stage_input: TInput | dict) -> TInput: ...

    def validate_output(self, stage_output: TOutput | dict) -> TOutput: ...

    def readiness_check(self, context: ExecutionContext | None = None) -> StageReadiness: ...

    def execute(
        self,
        stage_input: TInput | dict,
        context: ExecutionContext,
    ) -> StageResult[TOutput]: ...

    async def aexecute(
        self,
        stage_input: TInput | dict,
        context: ExecutionContext,
    ) -> StageResult[TOutput]: ...


class BaseSDLCStage(ABC, Generic[TInput, TOutput]):
    """Reusable base implementation enforcing typed validation, timing, and envelopes."""

    stage_id: StageId
    version: str = "1.0.0"
    variant: str = "default"
    input_model: type[TInput]
    output_model: type[TOutput]
    output_schema_version: str = "1.0.0"
    supported_modes: tuple[ExecutionMode, ...] = (ExecutionMode.MOCK,)
    is_mock_implementation: bool = False

    def validate_input(self, stage_input: TInput | dict) -> TInput:
        try:
            if isinstance(stage_input, self.input_model):
                return stage_input
            return self.input_model.model_validate(stage_input)
        except ValidationError as exc:
            raise StageValidationError(
                f"Invalid input for stage '{self.stage_id}': {exc}"
            ) from exc

    def validate_output(self, stage_output: TOutput | dict) -> TOutput:
        try:
            if isinstance(stage_output, self.output_model):
                return stage_output
            return self.output_model.model_validate(stage_output)
        except ValidationError as exc:
            raise StageValidationError(
                f"Invalid output for stage '{self.stage_id}': {exc}"
            ) from exc

    def readiness_check(self, context: ExecutionContext | None = None) -> StageReadiness:
        return StageReadiness(
            stage_id=self.stage_id,
            version=self.version,
            ready=True,
            supported_modes=list(self.supported_modes),
            details=f"Stage '{self.stage_id}' ({self.variant}) is ready.",
        )

    @abstractmethod
    def _run(
        self,
        validated_input: TInput,
        context: ExecutionContext,
    ) -> tuple[TOutput, SharedStageMetrics, ProviderInfo, list[str], list[ArtifactReference]]:
        """Execute stage logic and return output, metrics, provider, warnings, artifacts."""

    def _build_envelope(
        self,
        *,
        context: ExecutionContext,
        started_at: str,
        duration: float,
        output: TOutput | None,
        metrics: SharedStageMetrics,
        provider: ProviderInfo,
        warnings: list[str],
        errors: list[str],
        artifacts: list[ArtifactReference],
        status: StageStatus,
        input_artifact_versions: dict[str, str],
    ) -> StageResult[TOutput]:
        is_mock = self.is_mock_implementation or context.execution_mode == ExecutionMode.MOCK
        if is_mock:
            metrics = metrics.model_copy(update={"provenance": DataProvenance.MOCK})
            provider = provider.model_copy(update={"is_mock": True})
            if "Executed in mock mode; output is synthetic and not eligible for production gates." not in warnings:
                warnings = [
                    *warnings,
                    "Executed in mock mode; output is synthetic and not eligible for production gates.",
                ]
        metrics = metrics.model_copy(update={"automated_execution_seconds": round(duration, 6)})
        return StageResult[TOutput](
            stage_id=self.stage_id,
            stage_version=self.version,
            variant=self.variant,
            run_id=context.run_id,
            thread_id=context.thread_id,
            jira_issue_key=context.jira_issue_key,
            execution_mode=context.execution_mode,
            is_mock=is_mock,
            production_gate_eligible=not is_mock,
            status=status,
            output=output,
            artifacts=artifacts,
            started_at=started_at,
            ended_at=datetime.now(UTC).isoformat(),
            duration_seconds=round(duration, 6),
            warnings=warnings,
            errors=errors,
            metrics=metrics,
            provider=provider,
            input_artifact_versions=input_artifact_versions,
            output_schema_version=self.output_schema_version,
        )

    def execute(
        self,
        stage_input: TInput | dict,
        context: ExecutionContext,
    ) -> StageResult[TOutput]:
        started_at = datetime.now(UTC).isoformat()
        t0 = time.perf_counter()
        validated_input = self.validate_input(stage_input)
        input_versions = getattr(validated_input, "input_artifact_versions", {})
        try:
            raw_result = self._run(validated_input, context)
            if inspect.isawaitable(raw_result):
                raw_result = asyncio.run(raw_result)
            raw_output, metrics, provider, warnings, artifacts = raw_result
            validated_output = self.validate_output(raw_output)
            duration = time.perf_counter() - t0
            return self._build_envelope(
                context=context,
                started_at=started_at,
                duration=duration,
                output=validated_output,
                metrics=metrics,
                provider=provider,
                warnings=warnings,
                errors=[],
                artifacts=artifacts,
                status=StageStatus.COMPLETED,
                input_artifact_versions=dict(input_versions) if isinstance(input_versions, dict) else {},
            )
        except StageValidationError:
            raise
        except Exception as exc:
            duration = time.perf_counter() - t0
            raise StageExecutionError(
                f"Stage '{self.stage_id}' failed after {duration:.3f}s: {exc}"
            ) from exc

    async def aexecute(
        self,
        stage_input: TInput | dict,
        context: ExecutionContext,
    ) -> StageResult[TOutput]:
        return await asyncio.to_thread(self.execute, stage_input, context)
