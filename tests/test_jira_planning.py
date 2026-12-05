import pytest
from fastapi.testclient import TestClient

from coding_agent.api import planning_routes
from coding_agent.integrations import jira_client
from coding_agent.main import app
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ImplementationPlan,
    JiraTicketRef,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


def test_validate_issue_key():
    assert jira_client.validate_issue_key(" cp-2 ") == "CP-2"
    with pytest.raises(ValueError, match="Invalid Jira issue key"):
        jira_client.validate_issue_key("../bad")
    with pytest.raises(ValueError, match="Invalid Jira issue key"):
        jira_client.validate_issue_key("CP-0")


def test_adf_to_text_and_acceptance_criteria_extraction():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Add breed and weight to Pet."}],
            },
            {
                "type": "heading",
                "attrs": {"level": 2},
                "content": [{"type": "text", "text": "Acceptance Criteria:"}],
            },
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {"type": "text", "text": "Pet entity persists breed and weight"}
                                ],
                            }
                        ],
                    },
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {"type": "text", "text": "Unit and integration tests pass"}
                                ],
                            }
                        ],
                    },
                ],
            },
        ],
    }

    text = jira_client.adf_to_text(adf)
    assert "Add breed and weight to Pet." in text
    criteria = jira_client.extract_acceptance_criteria(text)
    assert criteria == [
        "Pet entity persists breed and weight",
        "Unit and integration tests pass",
    ]

    spaced = (
        "Acceptance Criteria\n\n"
        "1. First criterion.\n\n"
        "2. Second criterion.\n\n"
        "Notes:\n"
        "Out of scope note."
    )
    assert jira_client.extract_acceptance_criteria(spaced) == [
        "First criterion.",
        "Second criterion.",
    ]


def test_get_jira_issues_route(monkeypatch):
    monkeypatch.setattr(
        planning_routes,
        "list_open_issues",
        lambda jql=None: [
            jira_client.JiraIssueSummary(
                key="CP-2",
                summary="Add Breed and Weight fields",
                status="In Progress",
                issue_type="Task",
            )
        ],
    )
    response = TestClient(app).get("/planning/jira/issues")
    assert response.status_code == 200
    assert response.json()[0]["key"] == "CP-2"


def test_from_jira_route_invalid_key():
    response = TestClient(app).post("/planning/from-jira/invalid_key")
    assert response.status_code == 400


def test_from_jira_route_success(monkeypatch):
    req = RequirementInput(
        title="CP-2: Add Breed and Weight fields",
        description="Add breed and weight to Pet entity.",
        acceptance_criteria=["Pet persists breed and weight"],
    )
    monkeypatch.setattr(
        planning_routes,
        "fetch_issue_as_requirement",
        lambda key: req,
    )

    fake_result = {
        "requirement": req,
        "analysis": RequirementAnalysis(
            summary="Extend Pet entity with breed and weight.",
            functional_requirements=["Persist breed and weight"],
            non_functional_requirements=["Backward compatible migration"],
            ambiguities=[],
            assumptions=["Weight stored in kilograms"],
            clarification_questions=[],
        ),
        "breakdown": TaskBreakdown(
            tasks=[
                DevelopmentTask(
                    task_id="T1",
                    title="Update Pet model",
                    description="Add breed and weight properties.",
                    dependencies=[],
                )
            ]
        ),
        "plan": ImplementationPlan(
            technical_approach="Add JPA fields and Flyway/SQL migrations.",
            architecture_changes=["Pet entity and pets table"],
            implementation_steps=["Update entity", "Add migration", "Add tests"],
            testing_strategy=["Unit and integration tests"],
            security_considerations=["Validate input bounds"],
            risks=["Existing test fixtures may need defaults"],
        ),
        "execution_metrics": {
            "requirement_analysis_seconds": 0.1,
            "task_breakdown_seconds": 0.2,
            "implementation_planning_seconds": 0.3,
        },
        "approval": ApprovalState(status="pending"),
    }
    monkeypatch.setattr(
        planning_routes.planning_graph,
        "invoke",
        lambda payload, config=None: fake_result,
    )

    response = TestClient(app).post("/planning/from-jira/CP-2")
    assert response.status_code == 200
    body = response.json()
    assert body["requirement"]["title"] == "CP-2: Add Breed and Weight fields"
    assert len(body["breakdown"]["tasks"]) == 1
    assert body["execution_metrics"]["requirement_analysis_seconds"] == 0.1
    assert body["thread_id"]
    assert body["approval"]["status"] == "pending"


def test_from_text_auto_creates_jira_ticket_when_configured(monkeypatch):
    monkeypatch.setattr(planning_routes, "is_jira_configured", lambda: True)
    captured: dict = {}

    def fake_create(req, project_key=None, issue_type=None):
        captured["title"] = req.title
        captured["project_key"] = project_key
        captured["issue_type"] = issue_type
        return JiraTicketRef(
            key="CP-99",
            url="https://example.atlassian.net/browse/CP-99",
            created=True,
        )

    monkeypatch.setattr(planning_routes, "create_issue_from_requirement", fake_create)

    def fake_invoke(payload, config=None):
        req = payload["requirement"]
        captured["thread_id"] = config["configurable"]["thread_id"]
        captured["jira_ticket"] = payload["jira_ticket"]
        return {
            "requirement": req,
            "analysis": RequirementAnalysis(
                summary="Track vaccinations.",
                functional_requirements=["Log vaccination"],
                non_functional_requirements=[],
                ambiguities=[],
                assumptions=[],
                clarification_questions=[],
            ),
            "breakdown": TaskBreakdown(
                tasks=[
                    DevelopmentTask(
                        task_id="T1",
                        title="Create Vaccination entity",
                        description="Add JPA entity.",
                        dependencies=[],
                    )
                ]
            ),
            "plan": ImplementationPlan(
                technical_approach="Spring Data JPA",
                architecture_changes=["Vaccination entity"],
                implementation_steps=["Add entity and tests"],
                testing_strategy=["MockMvc tests"],
                security_considerations=["Bean validation"],
                risks=[],
            ),
            "execution_metrics": {
                "requirement_analysis_seconds": 0.1,
                "task_breakdown_seconds": 0.1,
                "implementation_planning_seconds": 0.1,
            },
            "approval": ApprovalState(status="pending"),
        }

    monkeypatch.setattr(planning_routes.planning_graph, "invoke", fake_invoke)

    response = TestClient(app).post(
        "/planning/from-text",
        json={
            "title": "Implement Pet Vaccination Record Tracking",
            "description": "Track vaccination records and booster reminders.",
            "acceptance_criteria": ["Display vaccinations on owner details"],
            "jira_project_key": "CP",
            "jira_issue_type": "Story",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert captured["project_key"] == "CP"
    assert captured["issue_type"] == "Story"
    assert body["jira_ticket"]["key"] == "CP-99"
    assert body["jira_ticket"]["created"] is True
    assert body["requirement"]["title"] == "CP-99: Implement Pet Vaccination Record Tracking"
    assert body["thread_id"] == captured["thread_id"]
    assert body["approval"]["status"] == "pending"
    assert captured["jira_ticket"].key == "CP-99"


def test_from_text_skips_jira_when_disabled(monkeypatch):
    monkeypatch.setattr(planning_routes, "is_jira_configured", lambda: True)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Jira creation should be skipped when create_jira_ticket=False")

    monkeypatch.setattr(planning_routes, "create_issue_from_requirement", fail_if_called)
    monkeypatch.setattr(
        planning_routes.planning_graph,
        "invoke",
        lambda payload, config=None: {
            "requirement": payload["requirement"],
            "analysis": RequirementAnalysis(
                summary="Summary",
                functional_requirements=[],
                non_functional_requirements=[],
                ambiguities=[],
                assumptions=[],
                clarification_questions=[],
            ),
            "breakdown": TaskBreakdown(tasks=[]),
            "plan": ImplementationPlan(
                technical_approach="Approach",
                architecture_changes=[],
                implementation_steps=[],
                testing_strategy=[],
                security_considerations=[],
                risks=[],
            ),
            "execution_metrics": {},
            "approval": ApprovalState(status="pending"),
        },
    )

    response = TestClient(app).post(
        "/planning/from-text",
        json={
            "title": "Local only requirement",
            "description": "Do not create Jira ticket.",
            "create_jira_ticket": False,
        },
    )
    assert response.status_code == 200
    assert response.json()["jira_ticket"] is None
    assert response.json()["thread_id"]
    assert response.json()["approval"]["status"] == "pending"

