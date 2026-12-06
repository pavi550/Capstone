from collections.abc import Callable

from pydantic import BaseModel

from coding_agent.core.contracts import StageMetadata
from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import StageNotFoundError
from coding_agent.core.stage_interface import SDLCStage

StageFactory = Callable[[], SDLCStage]


class StageRegistration:
    """Registry entry binding a stage ID & variant to real/mock factories and schemas."""

    def __init__(
        self,
        *,
        stage_id: StageId,
        variant: str = "default",
        version: str = "1.0.0",
        description: str = "",
        owner_team: str = "platform",
        input_model: type[BaseModel],
        output_model: type[BaseModel],
        output_schema_version: str = "1.0.0",
        supported_modes: tuple[ExecutionMode, ...] = (ExecutionMode.MOCK,),
        dependencies: tuple[StageId, ...] = (),
        real_factory: StageFactory | None = None,
        mock_factory: StageFactory | None = None,
    ):
        self.stage_id = stage_id
        self.variant = variant
        self.version = version
        self.description = description
        self.owner_team = owner_team
        self.input_model = input_model
        self.output_model = output_model
        self.output_schema_version = output_schema_version
        self.supported_modes = supported_modes
        self.dependencies = dependencies
        self.real_factory = real_factory
        self.mock_factory = mock_factory

    def metadata(self) -> StageMetadata:
        return StageMetadata(
            stage_id=self.stage_id,
            variant=self.variant,
            version=self.version,
            description=self.description,
            owner_team=self.owner_team,
            supported_modes=list(self.supported_modes),
            dependencies=list(self.dependencies),
            input_schema_name=self.input_model.__name__,
            output_schema_name=self.output_model.__name__,
            output_schema_version=self.output_schema_version,
        )

    def resolve(self, mode: ExecutionMode) -> SDLCStage:
        if mode == ExecutionMode.MOCK:
            if self.mock_factory is None:
                raise StageNotFoundError(
                    f"No mock implementation registered for stage '{self.stage_id}' ({self.variant})."
                )
            return self.mock_factory()
        if self.real_factory is not None:
            return self.real_factory()
        raise StageNotFoundError(
            f"No real/benchmark implementation registered for stage '{self.stage_id}' ({self.variant}); "
            "run in 'mock' mode or register a real implementation."
        )


class StageRegistry:
    """Central dependency-injection registry for SDLC stages and benchmark variants."""

    def __init__(self) -> None:
        self._entries: dict[tuple[StageId, str], StageRegistration] = {}

    def register(self, registration: StageRegistration, *, overwrite: bool = False) -> None:
        key = (registration.stage_id, registration.variant)
        if key in self._entries and not overwrite:
            raise ValueError(f"Stage '{registration.stage_id}' variant '{registration.variant}' is already registered.")
        self._entries[key] = registration

    def get_registration(
        self,
        stage_id: StageId | str,
        *,
        variant: str = "default",
    ) -> StageRegistration:
        sid = StageId(stage_id) if isinstance(stage_id, str) else stage_id
        entry = self._entries.get((sid, variant))
        if entry is None:
            raise StageNotFoundError(
                f"Stage '{sid}' with variant '{variant}' is not registered."
            )
        return entry

    def get_stage(
        self,
        stage_id: StageId | str,
        *,
        mode: ExecutionMode = ExecutionMode.MOCK,
        variant: str = "default",
    ) -> SDLCStage:
        return self.get_registration(stage_id, variant=variant).resolve(mode)

    def list_registrations(self) -> list[StageRegistration]:
        return list(self._entries.values())

    def list_metadata(self) -> list[StageMetadata]:
        return [entry.metadata() for entry in self._entries.values()]

    def list_variants(self, stage_id: StageId | str) -> list[str]:
        sid = StageId(stage_id) if isinstance(stage_id, str) else stage_id
        return sorted(variant for (entry_sid, variant) in self._entries if entry_sid == sid)
