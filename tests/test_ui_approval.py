import json
from copy import deepcopy
from pathlib import Path

import pytest
import requests
import streamlit as st
from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parents[1] / "ui" / "app.py"
THREAD_ID = "thread-approval-test"


def planning_result(status="pending"):
    return {
        "requirement": {
            "title": "CP-21: Add vaccination records",
            "description": "Track pet vaccination records.",
            "acceptance_criteria": ["Display records on owner details."],
            "testing_criteria": ["Verify records persist."],
        },
        "jira_ticket": {
            "key": "CP-21",
            "url": "https://example.atlassian.net/browse/CP-21",
            "created": True,
        },
        "analysis": {"summary": "Track vaccination records."},
        "breakdown": {"tasks": []},
        "plan": {
            "technical_approach": "Add a vaccination entity.",
            "architecture_changes": [],
            "implementation_steps": ["Add the entity."],
            "testing_strategy": ["Test persistence."],
            "security_considerations": [],
            "risks": [],
        },
        "execution_metrics": {
            "total_execution_seconds": 4.0,
            "requirement_analysis_seconds": 1.0,
            "task_breakdown_seconds": 1.0,
            "implementation_planning_seconds": 2.0,
        },
        "thread_id": THREAD_ID,
        "approval": {
            "status": status,
            "feedback": "",
            "reviewer": None,
            "requested_at": "2026-12-05T10:00:00+00:00",
            "decided_at": None,
            "revision_count": 0,
        },
    }


def render_result(monkeypatch, result=None):
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: pytest.fail("No planning POST expected."),
    )
    app_test = AppTest.from_file(APP_PATH).run(timeout=30)
    app_test.session_state["planning_result"] = result or planning_result()
    app_test.session_state["execution_history"] = [
        {"requirement": "CP-21: Add vaccination records"}
    ]
    return app_test.run(timeout=30)


class MockResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            response = requests.Response()
            response.status_code = self.status_code
            response._content = json.dumps(self.payload).encode()
            response.url = "http://test/planning/approval"
            raise requests.HTTPError(
                f"HTTP {self.status_code}",
                response=response,
            )


def set_review_fields(app_test, *, reviewer="Reviewer One", comments="Looks good."):
    app_test.text_input(key=f"approval_reviewer_{THREAD_ID}").set_value(reviewer)
    app_test.text_area(key=f"approval_comments_{THREAD_ID}").set_value(comments)
    return app_test.run(timeout=30)


def approval_response(result, decision, reviewer, feedback):
    updated = deepcopy(result)
    status = {
        "approve": "approved",
        "reject": "rejected",
        "revise": "revision_requested",
    }[decision]
    updated["approval"].update(
        {
            "status": status,
            "reviewer": reviewer,
            "feedback": feedback,
            "decided_at": "2026-12-05T10:05:00+00:00",
            "revision_count": int(decision == "revise"),
        }
    )
    return updated


def test_pending_plan_displays_approval_details_and_three_actions(monkeypatch):
    app_test = render_result(monkeypatch)

    labels = [button.label for button in app_test.button]
    assert "GO — Approve" in labels
    assert "Request Revision" in labels
    assert "NO GO — Reject" in labels
    assert any("CP-21" in element.value for element in app_test.markdown)
    assert any("pending" in str(element.value).lower() for element in app_test.markdown)
    assert any(
        "2026-12-05T10:00:00" in str(element.value)
        for element in app_test.markdown
    )


def test_go_approves_with_thread_and_preserves_plan_and_history(monkeypatch):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test)
    calls = []
    downloaded_json = []
    original_download_button = st.download_button

    def capture_download_button(*args, **kwargs):
        if kwargs.get("file_name") == "implementation_plan.json":
            downloaded_json.append(kwargs["data"])
        return original_download_button(*args, **kwargs)

    def fake_post(url, *, json, timeout):
        calls.append((url, json, timeout))
        return MockResponse(
            approval_response(original, "approve", "Reviewer One", "Looks good.")
        )

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(st, "download_button", capture_download_button)
    app_test.button(key=f"approval_go_{THREAD_ID}").click().run(timeout=30)

    updated = app_test.session_state["planning_result"]
    assert calls == [
        (
            f"http://127.0.0.1:8000/planning/{THREAD_ID}/approval",
            {
                "decision": "approve",
                "feedback": "Looks good.",
                "reviewer": "Reviewer One",
            },
            60,
        )
    ]
    assert updated["approval"]["status"] == "approved"
    assert updated["thread_id"] == THREAD_ID
    assert updated["jira_ticket"] == original["jira_ticket"]
    assert updated["requirement"] == original["requirement"]
    assert updated["analysis"] == original["analysis"]
    assert updated["breakdown"] == original["breakdown"]
    assert updated["plan"] == original["plan"]
    assert len(app_test.session_state["execution_history"]) == 1
    assert "GO — Approve" not in [button.label for button in app_test.button]
    assert any("Plan approved by Reviewer One." == item.value for item in app_test.success)
    raw_json = [json.loads(element.value) for element in app_test.json]
    assert any(item.get("approval", {}).get("status") == "approved" for item in raw_json)
    assert json.loads(downloaded_json[-1])["approval"]["status"] == "approved"


@pytest.mark.parametrize(
    ("decision", "button_key", "status"),
    [
        ("reject", "approval_reject", "rejected"),
        ("revise", "approval_revise", "revision_requested"),
    ],
)
def test_reject_and_revision_submit_expected_decision(
    monkeypatch,
    decision,
    button_key,
    status,
):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test, comments="Please adjust validation.")
    captured = {}

    def fake_post(_url, *, json, timeout):
        captured.update(json)
        return MockResponse(
            approval_response(
                original,
                decision,
                "Reviewer One",
                "Please adjust validation.",
            )
        )

    monkeypatch.setattr(requests, "post", fake_post)
    app_test.button(key=f"{button_key}_{THREAD_ID}").click().run(timeout=30)

    assert captured["decision"] == decision
    assert captured["reviewer"] == "Reviewer One"
    assert app_test.session_state["planning_result"]["approval"]["status"] == status
    assert len(app_test.session_state["execution_history"]) == 1
    assert (
        f"{button_key}_{THREAD_ID}"
        not in [button.key for button in app_test.button]
    )


def test_revision_requires_comments_without_calling_api(monkeypatch):
    app_test = render_result(monkeypatch)
    app_test = set_review_fields(app_test, comments="")
    calls = []
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    app_test.button(key=f"approval_revise_{THREAD_ID}").click().run(timeout=30)

    assert not calls
    assert app_test.session_state["planning_result"]["approval"]["status"] == "pending"
    assert any(
        "Enter review comments" in element.value
        for element in app_test.error
    )


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (404, "checkpoint was not found or has expired"),
        (409, "no longer awaiting approval"),
        (422, "rejected the approval request"),
        (502, "could not resume the planning workflow"),
    ],
)
def test_approval_http_errors_preserve_current_plan(
    monkeypatch,
    status_code,
    message,
):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test)
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: MockResponse(
            {"detail": "Backend approval error."},
            status_code=status_code,
        ),
    )

    app_test.button(key=f"approval_go_{THREAD_ID}").click().run(timeout=30)

    assert app_test.session_state["planning_result"] == original
    assert any(message in str(error.value).lower() for error in app_test.error)


@pytest.mark.parametrize(
    ("post_error", "message"),
    [
        (requests.ConnectionError("backend unavailable"), "Could not reach FastAPI"),
        (requests.Timeout("request timed out"), "outcome is unconfirmed"),
    ],
)
def test_unavailable_or_timed_out_api_preserves_plan(
    monkeypatch,
    post_error,
    message,
):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test)
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: (_ for _ in ()).throw(post_error))

    app_test.button(key=f"approval_go_{THREAD_ID}").click().run(timeout=30)

    assert app_test.session_state["planning_result"] == original
    assert any(message.lower() in str(error.value).lower() for error in app_test.error)


def test_invalid_approval_response_preserves_plan(monkeypatch):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test)
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: MockResponse({"thread_id": THREAD_ID}),
    )

    app_test.button(key=f"approval_go_{THREAD_ID}").click().run(timeout=30)

    assert app_test.session_state["planning_result"] == original
    assert any("invalid approval status" in item.value.lower() for item in app_test.error)


def test_unexpected_approval_status_preserves_plan(monkeypatch):
    original = planning_result()
    app_test = render_result(monkeypatch, original)
    app_test = set_review_fields(app_test)
    response_body = deepcopy(original)
    response_body["approval"]["status"] = "pending"
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: MockResponse(response_body),
    )

    app_test.button(key=f"approval_go_{THREAD_ID}").click().run(timeout=30)

    assert app_test.session_state["planning_result"] == original
    assert any("does not match the submitted decision" in item.value for item in app_test.error)


def test_old_plan_without_checkpoint_hides_approval_actions(monkeypatch):
    old_result = planning_result()
    old_result.pop("thread_id")
    old_result.pop("approval")
    app_test = render_result(monkeypatch, old_result)

    labels = [button.label for button in app_test.button]
    assert "GO — Approve" not in labels
    assert "Request Revision" not in labels
    assert "NO GO — Reject" not in labels
    assert any("pre-date approval support" in item.value for item in app_test.info)


def test_pending_plan_without_thread_id_hides_approval_actions(monkeypatch):
    result = planning_result()
    result["thread_id"] = None
    app_test = render_result(monkeypatch, result)

    labels = [button.label for button in app_test.button]
    assert "GO — Approve" not in labels
    assert "Request Revision" not in labels
    assert "NO GO — Reject" not in labels
    assert any("no valid thread ID" in item.value for item in app_test.warning)
