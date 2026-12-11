import importlib.abc
import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parents[1] / "ui" / "app.py"


class _BlockPandasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "pandas" or fullname.startswith("pandas."):
            raise ImportError(
                "DLL load failed while importing interval: "
                "An Application Control policy has blocked this file."
            )


def test_streamlit_ui_renders_without_pandas():
    finder = _BlockPandasFinder()
    saved_modules = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "pandas" or name.startswith("pandas.")
    }
    for name in saved_modules:
        sys.modules.pop(name, None)
    sys.meta_path.insert(0, finder)

    try:
        app_test = AppTest.from_file(APP_PATH).run(timeout=30)
        assert not app_test.exception

        # Populate a mock planning result and execution history to verify charts & tables
        app_test.session_state["planning_result"] = {
            "requirement": {
                "title": "CP-2: Add Breed and Weight",
                "description": "Add breed and weight fields.",
                "acceptance_criteria": ["Fields persist"],
            },
            "jira_ticket": {
                "key": "CP-2",
                "url": "https://example.atlassian.net/browse/CP-2",
                "created": True,
            },
            "analysis": {
                "summary": "Add breed and weight to Pet.",
                "functional_requirements": ["Persist breed and weight"],
                "non_functional_requirements": [],
                "ambiguities": [],
                "assumptions": [],
                "clarification_questions": [],
            },
            "breakdown": {
                "tasks": [
                    {
                        "task_id": "T1",
                        "title": "Update Pet entity",
                        "description": "Add columns",
                        "dependencies": [],
                    }
                ]
            },
            "plan": {
                "technical_approach": "JPA + migration",
                "architecture_changes": ["Pet entity"],
                "implementation_steps": ["Edit entity"],
                "testing_strategy": ["Unit tests"],
                "security_considerations": ["Input validation"],
                "risks": [],
            },
            "execution_metrics": {
                "total_execution_seconds": 3.5,
                "requirement_analysis_seconds": 1.0,
                "task_breakdown_seconds": 1.2,
                "implementation_planning_seconds": 1.3,
            },
        }
        app_test.session_state["ui_duration"] = 3.6
        app_test.session_state["execution_history"] = [
            {
                "timestamp": "2026-12-03T01:30:00",
                "jira_ticket": "CP-2",
                "jira_url": "https://example.atlassian.net/browse/CP-2",
                "requirement": "CP-2: Add Breed and Weight",
                "configured_provider": "openai",
                "configured_model": "gpt-4o-mini",
                "total_seconds": 3.5,
                "ui_seconds": 3.6,
                "analysis_seconds": 1.0,
                "breakdown_seconds": 1.2,
                "planning_seconds": 1.3,
            }
        ]
        app_test.run(timeout=30)
        assert not app_test.exception
    finally:
        sys.meta_path.remove(finder)
        sys.modules.update(saved_modules)


def test_control_centre_theme_config_and_components():
    import tomllib

    repo_root = Path(__file__).resolve().parents[1]
    config_path = repo_root / ".streamlit" / "config.toml"
    css_path = repo_root / "ui" / "styles" / "theme.css"
    assert config_path.exists()
    assert css_path.exists()

    cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
    theme = cfg["theme"]
    assert theme["light"]["primaryColor"] == "#2563EB"
    assert theme["light"]["backgroundColor"] == "#F8FAFC"
    assert theme["light"]["sidebar"]["backgroundColor"] == "#0F172A"
    assert theme["dark"]["backgroundColor"] == "#0B1120"
    assert theme["dark"]["sidebar"]["backgroundColor"] == "#070B14"

    from ui.components import (
        CAPSTONE_RESEARCH_TITLE,
        build_test_results_chart_option,
        count_diff_line_changes,
        status_pill_html,
    )
    from ui.components.diff_viewer import parse_diff_file_blocks

    assert "Coding Agents in Enterprise SDLC" in CAPSTONE_RESEARCH_TITLE

    # HTML escaping & icon+text pairing on status pills
    pill = status_pill_html("passed", custom_label="<script>alert(1)</script>")
    assert "<script>" not in pill
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in pill
    assert "✓" in pill

    sample_diff = (
        "diff --git a/src/Owner.java b/src/Owner.java\n"
        "--- a/src/Owner.java\n"
        "+++ b/src/Owner.java\n"
        "@@ -10,2 +10,3 @@\n"
        " String phone;\n"
        "-oldLine();\n"
        "+newLine1();\n"
        "+newLine2();\n"
    )
    assert count_diff_line_changes(sample_diff) == (2, 1)
    blocks = parse_diff_file_blocks(sample_diff)
    assert len(blocks) == 1
    assert blocks[0].file_path == "src/Owner.java"
    assert blocks[0].added == 2
    assert blocks[0].removed == 1

    chart = build_test_results_chart_option(passed=10, failed=1, skipped=2, not_executed=3)
    assert chart["series"][0]["type"] == "pie"
    values = {item["name"]: item["value"] for item in chart["series"][0]["data"]}
    assert values == {"Passed": 10, "Failed": 1, "Skipped": 2, "Not Executed": 3}


def test_open_selected_execution_from_sidebar_and_home_cards(monkeypatch):
    import requests

    sample_run = {
        "run_id": "exec-5fe1e3879cf2",
        "jira_issue_key": "CP-2",
        "jira_issue_url": "https://example.atlassian.net/browse/CP-2",
        "status": "blocked",
        "current_stage": "testing_agent",
        "testing_mode": "basic",
        "created_at": "2026-12-07T18:00:00+00:00",
        "failure_reason": "Branch 'feature/CP-2' belongs to another active execution 'exec-dd5ea6018618'.",
        "requirement": {
            "title": "CP-2: Add Pet Breed and Weight",
            "description": "Add breed and weight fields to Pet.",
            "acceptance_criteria": ["Breed persists", "Weight validates"],
            "testing_criteria": ["TC01: Valid breed"],
        },
        "approved_plan": {
            "technical_approach": "Add JPA columns",
            "architecture_changes": ["Pet entity"],
            "implementation_steps": ["Update Pet.java"],
            "testing_strategy": ["Unit tests"],
            "security_considerations": [],
            "risks": [],
        },
        "task_breakdown": {"tasks": [{"task_id": "T1", "title": "Edit Pet", "description": "Add fields", "dependencies": []}]},
        "target_repo": {"local_path": "repos/spring-petclinic"},
        "branch_workspace": {"feature_branch": "feature/CP-2", "base_commit_sha": "abc1234567"},
        "progress": {"progress_percent": 50.0},
        "stages": [{"stage": "testing_agent", "label": "Testing Agent", "status": "blocked", "attempt": 1}],
        "events": [{"timestamp": "2026-12-07T18:01:00+00:00", "stage": "testing_agent", "level": "warning", "message": "Blocked"}],
        "metrics": {"automated_execution_seconds": 42.5},
    }

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    fresh_run = {**sample_run, "run_id": "exec-fresh-999999", "status": "running", "failure_reason": None}

    def _fake_get(url, *args, **kwargs):
        if url.endswith("/executions"):
            return _FakeResp([sample_run])
        if url.endswith("/executions/exec-5fe1e3879cf2"):
            return _FakeResp(sample_run)
        if url.endswith("/executions/exec-fresh-999999"):
            return _FakeResp(fresh_run)
        if "/recovery-summary" in url:
            return _FakeResp({"run_id": "exec-dd5ea6018618", "current_status": "cancelled", "can_resume": False})
        raise AssertionError(f"Unexpected GET {url}")

    posted_payloads = []

    def _fake_post(url, *args, **kwargs):
        posted_payloads.append((url, kwargs.get("json")))
        if url.endswith("/executions/exec-dd5ea6018618/cancel-and-start-fresh"):
            from coding_agent.schemas.planning import PlanningResult

            body = kwargs.get("json") or {}
            # Must pass strict backend PlanningResult Pydantic validation (no missing execution_metrics!)
            PlanningResult.model_validate(body["planning_result"])
            return _FakeResp(
                {
                    "cancelled_run_id": "exec-dd5ea6018618",
                    "new_run_id": "exec-fresh-999999",
                    "new_run": {**sample_run, "run_id": "exec-fresh-999999", "status": "running", "failure_reason": None},
                    "message": "Cancelled exec-dd5ea6018618 and started fresh execution exec-fresh-999999.",
                }
            )
        if url.endswith("/executions/recover"):
            return _FakeResp({"recovered_count": 1})
        raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr(requests, "get", _fake_get)
    monkeypatch.setattr(requests, "post", _fake_post)

    # 1. Start on Home tab, load runs, verify clickable Home card opens the execution into Workflow
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["dashboard_execution_mode"] = "Home"
    at.run(timeout=30)
    assert not at.exception

    at.button(key="home_act_load_runs").click().run(timeout=30)
    assert not at.exception
    assert len(at.session_state["saved_execution_runs"]) == 1

    at.button(key="home_act_recover_runs").click().run(timeout=30)
    assert not at.exception
    assert any(url.endswith("/executions/recover") for url, _ in posted_payloads)

    at.button(key="home_open_exec-5fe1e3879cf2").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["dashboard_execution_mode"] == "Integrated SDLC Workflow"
    assert at.session_state["active_execution_run"]["run_id"] == "exec-5fe1e3879cf2"
    assert at.session_state["planning_result"]["jira_ticket"]["key"] == "CP-2"

    # 2. Click 'Cancel & Start Fresh' on the conflict banner and verify schema-valid PlanningResult is sent
    at.button(key="cancel_fresh_owner_exec-dd5ea6018618").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["active_execution_run"]["run_id"] == "exec-fresh-999999"


def test_metrics_tab_manual_vs_agentic_effort_comparison(monkeypatch):
    import requests

    from coding_agent.agents.effort_estimator import compute_effort_comparison
    from ui.components import (
        build_effort_composition_stacked_option,
        build_phase_effort_bar_option,
        build_portfolio_comparison_bar_option,
    )

    base_run = {
        "run_id": "exec-metrics-001",
        "jira_issue_key": "CP-9",
        "status": "completed",
        "testing_mode": "basic",
        "target_repo": {"local_path": "repos/spring-petclinic"},
        "requirement": {
            "title": "CP-9: Validate 10-digit Owner Telephone",
            "description": "Reject non-10-digit phone numbers.",
            "acceptance_criteria": ["Accept 10 digits", "Reject invalid"],
            "testing_criteria": ["TC01: Valid phone"],
        },
        "approved_plan": {"technical_approach": "Add Bean Validation @Pattern"},
        "correction_history": [{"attempt_number": 1}],
        "metrics": {
            "requirement_analysis_seconds": 30.0,
            "plan_generation_seconds": 30.0,
            "coding_agent_seconds": 90.0,
            "testing_seconds": 60.0,
            "ci_execution_seconds": 120.0,
            "automated_execution_seconds": 240.0,
            "human_active_review_seconds": 300.0,
            "human_modification_seconds": 60.0,
            "total_tokens": 12500,
            "provider_cost_usd": 0.042,
        },
    }
    estimate_payload = {
        "methodology_label": "LLM-Estimated Manual Baseline",
        "estimated_by_provider": "openai",
        "estimated_by_model": "gpt-4o-mini",
        "estimated_at": "2026-12-11T18:00:00+00:00",
        "complexity_tier": "Medium",
        "confidence": "high",
        "requirement_analysis_minutes": 15.0,
        "design_and_planning_minutes": 15.0,
        "implementation_minutes": 45.0,
        "test_authoring_minutes": 30.0,
        "local_testing_and_debugging_minutes": 20.0,
        "code_review_and_rework_minutes": 25.0,
        "total_manual_minutes": 150.0,
        "assumptions": ["Mid-level Java/Spring developer familiar with PetClinic"],
        "rationale": "Includes bean validation, i18n message bundles, and parameterized JUnit 5 tests.",
    }
    estimated_run = {**base_run, "manual_effort_estimate": estimate_payload}

    comp = compute_effort_comparison(estimated_run)
    assert comp["has_estimate"] is True
    assert comp["manual_total_min"] == 150.0
    assert comp["agentic_automated_min"] == 4.0
    assert comp["agentic_ci_min"] == 2.0
    assert comp["human_active_total_min"] == 6.0
    assert comp["agentic_active_total_min"] == 12.0
    assert comp["net_time_saved_min"] == 138.0
    assert comp["net_time_saved_pct"] == 92.0
    assert comp["human_effort_saved_pct"] == 96.0
    assert comp["speedup_factor"] == 12.5

    phase_opt = build_phase_effort_bar_option(comp)
    assert len(phase_opt["series"]) == 2
    stack_opt = build_effort_composition_stacked_option(comp)
    assert len(stack_opt["series"]) == 5
    port_opt = build_portfolio_comparison_bar_option([comp])
    assert len(port_opt["series"]) == 3

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    monkeypatch.setattr(requests, "get", lambda url, *a, **kw: _FakeResp([base_run]))
    monkeypatch.setattr(
        requests,
        "post",
        lambda url, *a, **kw: _FakeResp(estimated_run)
        if url.endswith("/executions/exec-metrics-001/estimate-manual-effort")
        else (_ for _ in ()).throw(AssertionError(f"Unexpected POST {url}")),
    )

    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["dashboard_execution_mode"] = "Metrics"
    at.run(timeout=30)
    assert not at.exception

    at.button(key="metrics_load_runs_btn").click().run(timeout=30)
    assert not at.exception
    assert len(at.session_state["saved_execution_runs"]) == 1

    at.button(key="metrics_est_exec-metrics-001").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["saved_execution_runs"][0]["manual_effort_estimate"]["total_manual_minutes"] == 150.0
    metric_labels = [m.label for m in at.metric]
    assert "Est. manual effort (LLM)" in metric_labels
    assert "Measured agentic effort" in metric_labels
    assert "Net time saved" in metric_labels
    assert "Human effort saved" in metric_labels
