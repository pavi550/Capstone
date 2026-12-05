from pathlib import Path

from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from coding_agent.config import REPO_ROOT
from coding_agent.graph import planning_workflow
from coding_agent.knowledge.context_service import (
    RepositoryContextBundle,
    build_repository_context_bundle,
    format_repository_context_for_prompt,
)
from coding_agent.main import app
from coding_agent.schemas.github import GitHubContext, GitHubRepositoryIdentity
from coding_agent.schemas.planning import (
    DevelopmentTask,
    ImplementationPlan,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


def test_real_petclinic_repository_context_bundle_and_api_endpoint(tmp_path):
    req = RequirementInput(
        title="CP-3: Implement Pagination for the Owners List",
        description="Paginate owners search in OwnerController and ownersList.html.",
        acceptance_criteria=["GET /owners returns paginated owners"],
        testing_criteria=["OwnerControllerTests verifies pagination"],
    )
    bundle = build_repository_context_bundle(
        req,
        target_repo_path="repos/spring-petclinic",
        refresh_github=False,
    )
    assert bundle.status in {"loaded", "degraded"}
    assert bundle.source_files_indexed >= 40
    assert bundle.test_files_indexed >= 15
    assert bundle.test_methods_indexed >= 50
    assert any("OwnerController.java" in p for p in bundle.relevant_source_files)
    assert any("OwnerControllerTests.java" in p for p in bundle.relevant_test_files)

    prompt_text = format_repository_context_for_prompt(bundle)
    assert "OwnerController.java" in prompt_text

    client = TestClient(app)
    resp = client.get("/planning/repository-context")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_files_indexed"] >= 40
    assert body["test_files_indexed"] >= 15


def test_planning_workflow_passes_repo_context_into_planner_nodes(monkeypatch):
    captured: dict[str, str] = {}
    sample_bundle = RepositoryContextBundle(
        status="loaded",
        target_repository="repos/spring-petclinic",
        repository_name="spring-petclinic",
        baseline_commit="abc123456789",
        working_tree_fingerprint="fp-petclinic-123",
        cache_hit=True,
        total_files_indexed=115,
        source_files_indexed=50,
        test_files_indexed=20,
        test_methods_indexed=86,
        languages=["Java", "HTML"],
        frameworks=["Spring Boot"],
        build_systems=["Maven"],
        relevant_source_files=[
            "src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java"
        ],
        relevant_test_files=[
            "src/test/java/org/springframework/samples/petclinic/owner/OwnerControllerTests.java"
        ],
        github_context=GitHubContext(
            status="connected",
            mcp_connection_status="connected",
            framework_repository=GitHubRepositoryIdentity(
                owner="pavi550",
                name="Capstone",
                url="https://github.com/pavi550/Capstone",
                role="framework",
            ),
            default_branch="main",
            local_branch="sdlcflow",
            synchronization_status="synchronized",
            available_mcp_tools=["get_repository", "list_branches", "list_commits"],
        ),
        summary="spring-petclinic: 115 indexed files",
    )

    monkeypatch.setattr(
        planning_workflow,
        "build_repository_context_bundle",
        lambda req, refresh_github=False: sample_bundle,
    )
    monkeypatch.setattr(
        planning_workflow,
        "analyze_requirement",
        lambda req: RequirementAnalysis(
            summary="Paginate owners",
            functional_requirements=["Paginate GET /owners"],
            non_functional_requirements=[],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
    )

    def fake_breakdown(analysis, repository_context=""):
        captured["breakdown_ctx"] = repository_context
        return TaskBreakdown(
            tasks=[
                DevelopmentTask(
                    task_id="T1",
                    title="Update OwnerController",
                    description="Add pagination guard.",
                )
            ]
        )

    def fake_plan(analysis, breakdown, repository_context=""):
        captured["plan_ctx"] = repository_context
        return ImplementationPlan(
            technical_approach="Spring Data Pageable",
            architecture_changes=["OwnerController.java"],
            implementation_steps=["T1: Update OwnerController.java"],
            testing_strategy=["Run OwnerControllerTests"],
            security_considerations=["Clamp page < 1"],
            risks=[],
        )

    monkeypatch.setattr(planning_workflow, "break_down_requirement", fake_breakdown)
    monkeypatch.setattr(planning_workflow, "generate_implementation_plan", fake_plan)

    graph = planning_workflow.create_planning_graph()
    result = graph.invoke(
        {
            "requirement": RequirementInput(
                title="CP-3: Owner pagination",
                description="Paginate owner list.",
            )
        },
        config={"configurable": {"thread_id": "test-repo-ctx-thread"}},
    )
    assert "OwnerController.java" in captured["breakdown_ctx"]
    assert "OwnerController.java" in captured["plan_ctx"]
    assert "GitHub MCP Status: connected" in captured["plan_ctx"]
    assert result["repository_context"].source_files_indexed == 50
    assert result["approval"].status == "pending"


def test_streamlit_displays_repository_kb_and_github_mcp_context():
    app_path = Path(REPO_ROOT / "ui" / "app.py")
    at = AppTest.from_file(app_path).run(timeout=30)
    assert not at.exception

    at.session_state["planning_result"] = {
        "requirement": {
            "title": "CP-3: Owner pagination",
            "description": "Paginate owner list.",
            "acceptance_criteria": ["Paginate GET /owners"],
            "testing_criteria": ["Verify OwnerControllerTests"],
        },
        "repository_context": {
            "status": "loaded",
            "repository_name": "spring-petclinic",
            "baseline_commit": "abc123456789",
            "working_tree_fingerprint": "fp1234567890",
            "cache_hit": True,
            "total_files_indexed": 115,
            "source_files_indexed": 50,
            "test_files_indexed": 20,
            "test_methods_indexed": 86,
            "languages": ["Java", "HTML"],
            "frameworks": ["Spring Boot"],
            "build_systems": ["Maven"],
            "relevant_source_files": [
                "src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java"
            ],
            "relevant_test_files": [
                "src/test/java/org/springframework/samples/petclinic/owner/OwnerControllerTests.java"
            ],
            "coding_standards": [".editorconfig"],
            "github_context": {
                "status": "connected",
                "mcp_connection_status": "connected",
                "synchronization_status": "synchronized",
                "default_branch": "main",
                "local_branch": "sdlcflow",
                "remote_branch": "sdlcflow",
                "working_tree_status": "clean",
                "framework_repository": {
                    "owner": "pavi550",
                    "name": "Capstone",
                    "url": "https://github.com/pavi550/Capstone",
                    "role": "framework",
                },
                "available_mcp_tools": ["get_repository", "list_branches", "list_commits"],
                "recent_commits": [
                    {"sha": "538da9bc", "message": "Modular SDLC foundation", "author": "pavi550"}
                ],
                "pull_requests": [],
                "warnings": [],
                "errors": [],
            },
            "summary": "spring-petclinic: 115 indexed files",
            "warnings": [],
        },
        "analysis": {"summary": "Paginate owners"},
        "breakdown": {"tasks": []},
        "plan": {
            "technical_approach": "Spring Data Pageable",
            "architecture_changes": [],
            "implementation_steps": ["Update OwnerController"],
            "testing_strategy": ["OwnerControllerTests"],
            "security_considerations": [],
            "risks": [],
        },
        "execution_metrics": {
            "total_execution_seconds": 3.2,
            "requirement_analysis_seconds": 1.0,
            "repository_context_seconds": 0.2,
            "task_breakdown_seconds": 1.0,
            "implementation_planning_seconds": 1.0,
        },
        "thread_id": "thread-repo-ui",
        "approval": {"status": "pending", "revision_count": 0},
    }
    at.run(timeout=30)
    assert not at.exception
    metric_labels = [m.label for m in at.metric]
    assert "Repository Context" in metric_labels
    assert "Indexed Files" in metric_labels
    assert "GitHub Status" in metric_labels
    assert "MCP Tools" in metric_labels
