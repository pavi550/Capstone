from typing import Any

from langgraph.checkpoint.memory import InMemorySaver


class CheckpointManager:
    """Central checkpoint store for modular SDLC workflow threads."""

    def __init__(self) -> None:
        self.checkpointer = InMemorySaver()
        self._run_to_thread: dict[str, str] = {}

    def bind_run(self, run_id: str, thread_id: str) -> None:
        self._run_to_thread[run_id] = thread_id

    def get_thread_id(self, run_id: str) -> str | None:
        return self._run_to_thread.get(run_id)

    def config_for(self, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}


default_checkpoint_manager = CheckpointManager()
