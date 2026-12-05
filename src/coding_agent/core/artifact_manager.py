import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from coding_agent.config import REPO_ROOT
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import ExecutionMode
from coding_agent.core.errors import ArtifactError, ArtifactPathError

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")
_MANIFEST_LOCK = threading.RLock()


def _validate_segment(value: str, label: str) -> str:
    clean = value.strip()
    if not clean or clean in {".", ".."} or not _SAFE_SEGMENT.fullmatch(clean):
        raise ArtifactPathError(f"Unsafe artifact {label}: '{value}'.")
    return clean


class ArtifactManager:
    """Run-scoped, immutable/versioned artifact manager with checksums and path guards."""

    def __init__(self, root_dir: str | Path | None = None):
        if root_dir is None:
            self.root_dir = (REPO_ROOT / "artifacts").resolve()
        else:
            candidate = Path(root_dir).expanduser()
            self.root_dir = (
                candidate.resolve()
                if candidate.is_absolute()
                else (REPO_ROOT / candidate).resolve()
            )

    def _safe_resolve(self, *parts: str) -> Path:
        target = self.root_dir.joinpath(*parts).resolve()
        try:
            target.relative_to(self.root_dir)
        except ValueError as exc:
            raise ArtifactPathError(
                f"Artifact path escapes allowed root '{self.root_dir}'."
            ) from exc
        return target

    def run_dir(self, run_id: str) -> Path:
        return self._safe_resolve(_validate_segment(run_id, "run_id"))

    def _manifest_path(self, run_id: str) -> Path:
        return self._safe_resolve(_validate_segment(run_id, "run_id"), "manifest.json")

    def load_manifest(self, run_id: str) -> dict[str, Any]:
        with _MANIFEST_LOCK:
            manifest_path = self._manifest_path(run_id)
            if not manifest_path.is_file():
                return {
                    "run_id": run_id,
                    "created_at": datetime.now(UTC).isoformat(),
                    "artifacts": [],
                }
            with manifest_path.open(encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
                raise ArtifactError(f"Corrupt manifest for run '{run_id}'.")
            return data

    def _save_manifest(self, run_id: str, manifest: dict[str, Any]) -> None:
        manifest_path = self._manifest_path(run_id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=manifest_path.parent,
                prefix=".manifest.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                temp_path = Path(fh.name)
                json.dump(manifest, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            temp_path.replace(manifest_path)
        except OSError:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

    def _next_version(self, manifest: dict[str, Any], stage: str, name: str) -> int:
        existing = [
            int(item.get("version", 0))
            for item in manifest.get("artifacts", [])
            if item.get("producer_stage") == stage and item.get("artifact_type") == name
        ]
        return (max(existing) + 1) if existing else 1

    def save_json(
        self,
        *,
        run_id: str,
        stage: str,
        artifact_name: str,
        payload: BaseModel | dict[str, Any],
        schema_version: str = "1.0.0",
        baseline_commit: str = "unknown",
        execution_mode: ExecutionMode = ExecutionMode.MOCK,
        upstream_artifact_ids: list[str] | None = None,
    ) -> ArtifactReference:
        clean_run = _validate_segment(run_id, "run_id")
        clean_stage = _validate_segment(stage, "stage")
        clean_name = _validate_segment(artifact_name.removesuffix(".json"), "artifact_name")

        with _MANIFEST_LOCK:
            manifest = self.load_manifest(clean_run)
            version = self._next_version(manifest, clean_stage, f"{clean_name}.json")
            filename = f"{clean_name}.v{version}.json"
            artifact_path = self._safe_resolve(clean_run, clean_stage, filename)
            if artifact_path.exists():
                raise ArtifactError(f"Refusing to overwrite immutable artifact '{filename}'.")

            data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
            encoded = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            sha256 = hashlib.sha256(encoded).hexdigest()

            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path.write_bytes(encoded)

            artifact_id = f"{clean_run}:{clean_stage}:{clean_name}:v{version}"
            ref = ArtifactReference(
                artifact_id=artifact_id,
                artifact_type=f"{clean_name}.json",
                schema_version=schema_version,
                producer_stage=clean_stage,
                run_id=clean_run,
                relative_path=artifact_path.relative_to(self.root_dir).as_posix(),
                sha256=sha256,
                size_bytes=len(encoded),
                baseline_commit=baseline_commit,
                execution_mode=execution_mode,
                version=version,
                upstream_artifact_ids=list(upstream_artifact_ids or []),
            )
            manifest["artifacts"].append(ref.model_dump(mode="json"))
            self._save_manifest(clean_run, manifest)
            return ref

    def save_text(
        self,
        *,
        run_id: str,
        stage: str,
        artifact_name: str,
        extension: str,
        content: str,
        schema_version: str = "1.0.0",
        baseline_commit: str = "unknown",
        execution_mode: ExecutionMode = ExecutionMode.MOCK,
        upstream_artifact_ids: list[str] | None = None,
    ) -> ArtifactReference:
        clean_run = _validate_segment(run_id, "run_id")
        clean_stage = _validate_segment(stage, "stage")
        clean_name = _validate_segment(artifact_name, "artifact_name")
        clean_ext = _validate_segment(extension.lstrip("."), "extension")

        with _MANIFEST_LOCK:
            manifest = self.load_manifest(clean_run)
            artifact_type = f"{clean_name}.{clean_ext}"
            version = self._next_version(manifest, clean_stage, artifact_type)
            filename = f"{clean_name}.v{version}.{clean_ext}"
            artifact_path = self._safe_resolve(clean_run, clean_stage, filename)
            if artifact_path.exists():
                raise ArtifactError(f"Refusing to overwrite immutable artifact '{filename}'.")

            encoded = content.replace("\r\n", "\n").encode("utf-8")
            sha256 = hashlib.sha256(encoded).hexdigest()

            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path.write_bytes(encoded)

            artifact_id = f"{clean_run}:{clean_stage}:{clean_name}.{clean_ext}:v{version}"
            ref = ArtifactReference(
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                schema_version=schema_version,
                producer_stage=clean_stage,
                run_id=clean_run,
                relative_path=artifact_path.relative_to(self.root_dir).as_posix(),
                sha256=sha256,
                size_bytes=len(encoded),
                baseline_commit=baseline_commit,
                execution_mode=execution_mode,
                version=version,
                upstream_artifact_ids=list(upstream_artifact_ids or []),
            )
            manifest["artifacts"].append(ref.model_dump(mode="json"))
            self._save_manifest(clean_run, manifest)
            return ref

    def list_artifacts(self, run_id: str) -> list[ArtifactReference]:
        manifest = self.load_manifest(run_id)
        return [ArtifactReference.model_validate(item) for item in manifest.get("artifacts", [])]

    def get_artifact_reference(self, run_id: str, artifact_id: str) -> ArtifactReference:
        for ref in self.list_artifacts(run_id):
            if ref.artifact_id == artifact_id:
                return ref
        raise ArtifactError(f"Artifact '{artifact_id}' not found in run '{run_id}'.")

    def read_artifact_bytes(self, ref: ArtifactReference) -> bytes:
        path = self._safe_resolve(*Path(ref.relative_path).parts)
        if not path.is_file():
            raise ArtifactError(f"Artifact file missing at '{ref.relative_path}'.")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != ref.sha256:
            raise ArtifactError(
                f"Checksum mismatch for artifact '{ref.artifact_id}': expected {ref.sha256}, got {digest}."
            )
        return raw

    def read_json(self, ref: ArtifactReference) -> dict[str, Any]:
        return json.loads(self.read_artifact_bytes(ref).decode("utf-8"))
