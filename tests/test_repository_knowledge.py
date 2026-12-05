import hashlib
import subprocess

import pytest

from coding_agent.config import Settings
from coding_agent.knowledge.knowledge_base import (
    create_or_load_knowledge_base,
    load_current_knowledge_base,
)
from coding_agent.knowledge.source_inventory import (
    build_source_inventory,
    create_repository_snapshot,
)
from coding_agent.knowledge.test_inventory import build_test_inventory


def _git(path, *args):
    subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _create_repository(path):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Knowledge Test")
    _git(path, "config", "user.email", "knowledge@example.com")
    (path / ".gitignore").write_text("ignored/\n")
    (path / "pom.xml").write_text(
        """<project xmlns="http://maven.apache.org/POM/4.0.0">
          <groupId>org.example</groupId><artifactId>demo</artifactId><version>1.0</version>
          <properties><java.version>17</java.version></properties>
          <dependencies><dependency><groupId>org.junit.jupiter</groupId>
          <artifactId>junit-jupiter</artifactId><scope>test</scope></dependency></dependencies>
        </project>"""
    )
    (path / ".editorconfig").write_text("root = true\n")
    (path / "src/checkstyle/checkstyle.xml").parent.mkdir(parents=True)
    (path / "src/checkstyle/checkstyle.xml").write_text("<module name='Checker'/>")
    (path / "mvnw").write_text("#!/bin/sh\n")
    (path / "README.md").write_text(
        "# Demo\n\n```bash\n./mvnw spring-boot:run\n```\n"
    )
    source_path = path / "src/main/java/example/OwnerController.java"
    source_path.parent.mkdir(parents=True)
    source_path.write_text(
        """package example;
import org.springframework.stereotype.Controller;
@Controller
public class OwnerController {
    @GetMapping("/owners")
    public String listOwners() {
        return "owners";
    }
}
"""
    )
    (source_path.parent / "Owner.java").write_text(
        """package example;
import jakarta.persistence.Entity;
@Entity
public class Owner {}
"""
    )
    (source_path.parent / "OwnerRepository.java").write_text(
        """package example;
import java.util.List;
public interface OwnerRepository {
    List<Owner> findByLastName(String lastName);
}
"""
    )
    test_path = path / "src/test/java/example/OwnerControllerTests.java"
    test_path.parent.mkdir(parents=True)
    test_path.write_text(
        """package example;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.Mock;
class OwnerControllerTests {
    @Mock
    Object repository;
    @BeforeEach
    void setUp() {}
    @Test
    void listOwners() {}
}
"""
    )
    (path / "src/main/resources/application.properties").parent.mkdir(parents=True)
    (path / "src/main/resources/application.properties").write_text(
        "spring.application.name=demo\nspring.datasource.password=not-for-index\n"
    )
    (path / "ignored/Hidden.java").parent.mkdir(parents=True)
    (path / "ignored/Hidden.java").write_text("class Hidden {}")
    (path / ".env").write_text("SECRET=not-for-index\n")
    (path / "private.pem").write_text("not-for-index")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "initial")
    return source_path


def _settings(repository, cache_directory):
    return Settings(
        _env_file=None,
        target_repo_path=str(repository),
        repository_knowledge_base_dir=str(cache_directory),
    )


def test_source_and_test_inventories_extract_evidence_and_link_names(tmp_path):
    repository = tmp_path / "demo"
    _create_repository(repository)
    snapshot = create_repository_snapshot(repository, repository)

    source = build_source_inventory(snapshot)
    tests = build_test_inventory(source)

    controller = next(
        item
        for item in source["components"]["controllers"]
        if item["name"] == "OwnerController"
    )
    assert controller["annotations"] == ["Controller"]
    controller_file = next(
        item for item in source["files"] if item["path"].endswith("OwnerController.java")
    )
    method = next(item for item in controller_file["methods"] if item["name"] == "listOwners")
    assert method["annotations"] == ["GetMapping"]
    assert method["evidence"]["line_start"] == 5
    assert "example" in source["packages"]
    owner_file = next(item for item in source["files"] if item["path"].endswith("/Owner.java"))
    assert any(item["name"] == "Owner" for item in owner_file["types"])
    repository_file = next(
        item for item in source["files"] if item["path"].endswith("/OwnerRepository.java")
    )
    assert any(item["name"] == "findByLastName" for item in repository_file["methods"])
    assert any(item["name"] == "OwnerRepository" for item in source["components"]["repositories"])
    maven_project = source["build_metadata"]["maven"][0]
    assert maven_project["artifact_id"] == "demo"
    assert maven_project["java_version"] == "17"
    guidance = {item["path"]: item["kind"] for item in source["repository_guidance"]}
    assert guidance[".editorconfig"] == "coding_conventions"
    assert guidance["src/checkstyle/checkstyle.xml"] == "coding_conventions"

    test_method = next(item for item in tests["test_methods"] if item["name"] == "listOwners")
    assert test_method["identifier"] == "example.OwnerControllerTests#listOwners"
    assert tests["test_classes"][0]["classification"] == "unit_heuristic"
    assert tests["test_classes"][0]["mocking_dependencies"] == ["org.mockito.Mock"]
    relationship = next(
        item for item in tests["source_test_relationships"]
        if item["source_type"] == "example.OwnerController"
    )
    assert relationship["status"] == "potential_name_match"
    repository_relationship = next(
        item for item in tests["source_test_relationships"]
        if item["source_type"] == "example.OwnerRepository"
    )
    assert repository_relationship["status"] == "no_name_match"
    assert tests["execution_status"] == "not_run"


def test_snapshot_respects_gitignore_and_excludes_secrets(tmp_path):
    repository = tmp_path / "demo"
    _create_repository(repository)

    snapshot = create_repository_snapshot(repository, repository)
    paths = {item.relative_path for item in snapshot.files}
    inventory = build_source_inventory(snapshot)
    serialized = str(inventory)

    assert "ignored/Hidden.java" not in paths
    assert ".env" not in paths
    assert "private.pem" not in paths
    assert "src/main/resources/application.properties" in paths
    assert "not-for-index" not in serialized
    assert not any(item["key"] == "spring.datasource.password" for item in inventory["configuration_keys"])
    assert "./mvnw spring-boot:run" in {
        item["command"] for item in inventory["documented_build_commands"]
    }
    assert "./mvnw test" in {
        item["command"] for item in inventory["inferred_test_commands"]
    }
    assert inventory["modules"][0]["path"] == "."


def test_knowledge_base_cache_load_refresh_and_corruption_recovery(tmp_path):
    repository = tmp_path / "demo"
    cache_directory = tmp_path / "knowledge"
    source_path = _create_repository(repository)
    config = _settings(repository, cache_directory)

    first = create_or_load_knowledge_base(config)
    path_hash = hashlib.sha256(str(repository.resolve()).encode()).hexdigest()[:12]
    cache_path = cache_directory / f"demo-{path_hash}.json"
    assert first["metrics"]["cache_miss"]
    assert cache_path.is_file()
    assert cache_path.parent != repository
    assert cache_path.stat().st_size == first["metrics"]["knowledge_base_size_bytes"]
    assert not list(cache_directory.glob("*.tmp"))
    assert first["repository_metadata"]["working_tree_fingerprint"]
    assert first["repository_metadata"]["target_directory_name"] == "demo"
    assert first["repository_metadata"]["target_identity"]["name"] == "demo"

    second = create_or_load_knowledge_base(config)
    assert second["metrics"]["cache_hit"]
    loaded = load_current_knowledge_base(config)
    assert loaded["schema_version"] == 1
    assert loaded["metrics"]["cache_miss_reason"] is None

    source_path.write_text(source_path.read_text() + "\n// changed\n")
    refreshed = create_or_load_knowledge_base(config)
    assert not refreshed["metrics"]["cache_hit"]
    assert refreshed["metrics"]["cache_miss_reason"] == "metadata_or_fingerprint_changed"

    cache_path.write_text("{corrupt")
    recovered = create_or_load_knowledge_base(config)
    assert not recovered["metrics"]["cache_hit"]
    assert recovered["metrics"]["cache_miss_reason"] == "corrupt_or_unsupported"
    assert recovered["schema_version"] == 1


def test_knowledge_base_cache_cannot_be_written_inside_target_repository(tmp_path):
    repository = tmp_path / "demo"
    _create_repository(repository)
    config = _settings(repository, repository / "knowledge")

    with pytest.raises(ValueError, match="outside the target repository"):
        create_or_load_knowledge_base(config)
