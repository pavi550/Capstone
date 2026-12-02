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
