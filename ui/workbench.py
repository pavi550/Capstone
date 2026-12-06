import json
from pathlib import Path

import streamlit as st

from coding_agent.config import REPO_ROOT
from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import SDLCFrameworkError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.graph.sdlc_workflow import run_sdlc_workflow
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.workflow import WorkflowRunRequest
from coding_agent.stages.registry import get_default_registry

# Strictly allowlisted fixture catalog (never exposes unrestricted filesystem access)
STAGE_FIXTURES: dict[str, list[tuple[str, str]]] = {
    StageId.PLANNING.value: [
        ("CP-3 Owner Pagination (Planning Input)", "fixtures/planning/input.json"),
    ],
    StageId.REPOSITORY_CONTEXT.value: [
        ("CP-3 PetClinic Repository Context Input", "fixtures/repository_context/input.json"),
    ],
    StageId.PLAN_VALIDATION.value: [
        ("CP-3 Plan Validation Input", "fixtures/planning/plan_validation_input.json"),
    ],
    StageId.IMPLEMENTATION.value: [
        ("CP-3 Implementation Input", "fixtures/implementation/input.json"),
    ],
    StageId.TESTING.value: [
        ("CP-3 Testing Input", "fixtures/testing/input.json"),
    ],
    StageId.QUALITY.value: [
        ("CP-3 Quality & Security Input", "fixtures/quality/input.json"),
    ],
    StageId.CODE_REVIEW.value: [
        ("CP-3 Ensemble Code Review Input", "fixtures/review/input.json"),
    ],
    StageId.SCORING.value: [
        ("CP-3 Scoring & Benchmarking Input", "fixtures/scoring/input.json"),
    ],
    StageId.FINAL_APPROVAL.value: [
        ("CP-3 Final Approval Input", "fixtures/scoring/final_approval_input.json"),
    ],
    StageId.DELIVERY.value: [
        ("CP-3 Delivery Input (Dry-Run)", "fixtures/scoring/delivery_input.json"),
    ],
    "end_to_end_workflow": [
        ("CP-3 End-to-End Requirement Fixture", "fixtures/requirements/cp3_requirement.json"),
    ],
}

STAGE_LABELS: dict[str, str] = {
    StageId.PLANNING.value: "Planning",
    StageId.REPOSITORY_CONTEXT.value: "Repository Context",
    StageId.PLAN_VALIDATION.value: "Plan Validation",
    StageId.IMPLEMENTATION.value: "Code Implementation",
    StageId.TESTING.value: "Testing",
    StageId.QUALITY.value: "Quality and Security",
    StageId.CODE_REVIEW.value: "Ensemble Code Review",
    StageId.SCORING.value: "Scoring",
    StageId.FINAL_APPROVAL.value: "Final Approval",
    StageId.DELIVERY.value: "Delivery",
    "end_to_end_workflow": "End-to-End Workflow",
}

st.set_page_config(
    page_title="SDLC Stage Development Workbench",
    page_icon=":material/construction:",
    layout="wide",
    initial_sidebar_state="expanded",
)

if "workbench_result" not in st.session_state:
    st.session_state.workbench_result = None
if "workbench_run_ids" not in st.session_state:
    st.session_state.workbench_run_ids = []


def _load_allowlisted_fixture(relative_path: str) -> dict:
    fixtures_root = (REPO_ROOT / "fixtures").resolve()
    target = (REPO_ROOT / relative_path).resolve()
    target.relative_to(fixtures_root)
    return json.loads(target.read_text(encoding="utf-8"))


registry = get_default_registry()
artifact_manager = ArtifactManager()

with st.sidebar:
    st.title(":material/construction: Stage Workbench")
    st.caption(
        "Independent team development & contract verification harness. "
        "Separate from the main SDLC UI (ui/app.py)."
    )
    st.divider()

    selected_target = st.selectbox(
        "Select stage or workflow",
        options=list(STAGE_LABELS.keys()),
        format_func=lambda key: STAGE_LABELS[key],
    )

    mode_str = (
        st.segmented_control(
            "Execution mode",
            options=[ExecutionMode.MOCK.value, ExecutionMode.REAL.value],
            default=ExecutionMode.MOCK.value,
        )
        or ExecutionMode.MOCK.value
    )
    execution_mode = ExecutionMode(mode_str)

    if selected_target != "end_to_end_workflow":
        variants = registry.list_variants(selected_target)
        selected_variant = st.selectbox("Stage variant", options=variants)
    else:
        selected_variant = "default"

    jira_key = st.text_input("Jira reference key (optional)", value="CP-3").strip().upper() or None

    if st.button("Clear workbench output", width="stretch"):
        st.session_state.workbench_result = None
        st.rerun()

st.title("SDLC Stage Development Workbench")
st.caption(
    "Execute any SDLC stage independently using validated CP-3 mock fixtures, inspect "
    "Pydantic contracts, review metrics, and download immutable artifacts."
)
st.divider()

# Stage metadata & readiness panel
if selected_target != "end_to_end_workflow":
    registration = registry.get_registration(selected_target, variant=selected_variant)
    meta = registration.metadata()
    try:
        stage_instance = registration.resolve(execution_mode)
        readiness = stage_instance.readiness_check()
        readiness_ok = readiness.ready
        readiness_detail = readiness.details
    except SDLCFrameworkError as exc:
        readiness_ok = False
        readiness_detail = str(exc)

    col_m1, col_m2, col_m3, col_m4 = st.columns(4)
    col_m1.metric("Stage ID", meta.stage_id.value)
    col_m2.metric("Owner Team", meta.owner_team)
    col_m3.metric("Schema Version", meta.output_schema_version)
    col_m4.metric("Readiness", "Ready" if readiness_ok else "Unavailable")
    st.caption(f"{meta.description} — {readiness_detail}")
else:
    st.info(
        "End-to-End Workflow runs the full modular LangGraph SDLC skeleton "
        "(planning -> context -> validation -> implementation -> parallel testing/quality/review "
        "-> consolidated review -> scoring -> final approval -> delivery)."
    )

# Fixture selection & optional prior artifact inspection
fixtures_for_target = STAGE_FIXTURES.get(selected_target, [])
fixture_names = [label for label, _ in fixtures_for_target]
chosen_fixture_label = st.selectbox("Input fixture", options=fixture_names)
chosen_fixture_path = dict(fixtures_for_target)[chosen_fixture_label]
loaded_payload = _load_allowlisted_fixture(chosen_fixture_path)

col_schema, col_artifact = st.columns(2)
with col_schema, st.expander("Inspect Input Schema & Fixture Payload"):
    if selected_target != "end_to_end_workflow":
        st.markdown("**Pydantic Input Schema**")
        st.json(registration.input_model.model_json_schema())
    st.markdown("**Selected Fixture Payload**")
    st.json(loaded_payload)

with col_artifact, st.expander("Inspect Run Artifacts"):
    if st.session_state.workbench_run_ids:
        chosen_run = st.selectbox(
            "Select run ID",
            options=list(reversed(st.session_state.workbench_run_ids)),
        )
        refs = artifact_manager.list_artifacts(chosen_run)
        if refs:
            chosen_art = st.selectbox(
                "Select artifact",
                options=[ref.artifact_id for ref in refs],
            )
            ref_obj = artifact_manager.get_artifact_reference(chosen_run, chosen_art)
            st.json(ref_obj.model_dump(mode="json"))
        else:
            st.caption("No artifacts recorded for this run yet.")
    else:
        st.caption("Run a stage or workflow to inspect generated artifacts here.")

execute_label = (
    "Execute End-to-End Workflow"
    if selected_target == "end_to_end_workflow"
    else f"Execute {STAGE_LABELS[selected_target]} Stage"
)
if st.button(execute_label, type="primary", width="stretch"):
    try:
        if selected_target == "end_to_end_workflow":
            req_data = loaded_payload.get("requirement", loaded_payload)
            wf_request = WorkflowRunRequest(
                requirement=RequirementInput.model_validate(req_data),
                jira_issue_key=jira_key,
                execution_mode=execution_mode,
            )
            wf_result = run_sdlc_workflow(wf_request)
            result_dict = wf_result.model_dump(mode="json")
            st.session_state.workbench_result = {"kind": "workflow", "data": result_dict}
            if wf_result.run_id not in st.session_state.workbench_run_ids:
                st.session_state.workbench_run_ids.append(wf_result.run_id)
        else:
            context = ExecutionContext(
                jira_issue_key=jira_key,
                execution_mode=execution_mode,
            )
            stage_impl = registry.get_stage(
                selected_target,
                mode=execution_mode,
                variant=selected_variant,
            )
            stage_res = stage_impl.execute(loaded_payload, context)
            result_dict = stage_res.model_dump(mode="json")
            st.session_state.workbench_result = {"kind": "stage", "data": result_dict}
            if stage_res.run_id not in st.session_state.workbench_run_ids:
                st.session_state.workbench_run_ids.append(stage_res.run_id)
    except (SDLCFrameworkError, ValueError, OSError) as exc:
        st.error(f"Execution failed: {exc}")

result_bundle = st.session_state.workbench_result
if result_bundle:
    data = result_bundle["data"]
    st.divider()

    is_mock = (
        data.get("is_mock", False)
        or data.get("execution_mode") == ExecutionMode.MOCK.value
    )
    if is_mock:
        st.warning(
            "Mock Mode Result: Output was generated by a deterministic mock implementation. "
            "Mock results are clearly distinguished from measured results and cannot satisfy "
            "production quality or delivery gates."
        )

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Run ID", str(data.get("run_id", ""))[:12])
    c2.metric("Status", str(data.get("status", "unknown")))
    c3.metric("Mode", str(data.get("execution_mode", "mock")))
    duration_val = data.get("duration_seconds", data.get("total_execution_seconds", 0.0))
    c4.metric("Duration", f"{float(duration_val or 0.0):.4f}s")

    tab_out, tab_metrics, tab_artifacts, tab_raw = st.tabs(
        ["Structured Output", "Execution Metrics", "Artifacts", "Raw JSON"]
    )
    with tab_out:
        if result_bundle["kind"] == "stage":
            stage_out = data.get("output") or {}
            if data.get("stage_id") == StageId.REPOSITORY_CONTEXT.value and isinstance(stage_out, dict):
                rk1, rk2, rk3, rk4 = st.columns(4)
                rk1.metric("Indexed Files", int(stage_out.get("total_files_indexed") or 0))
                rk2.metric("Source Files", int(stage_out.get("source_files_indexed") or 0))
                rk3.metric("Test Files", int(stage_out.get("test_files_indexed") or 0))
                rk4.metric("Test Methods", int(stage_out.get("test_methods_indexed") or 0))
                st.write(
                    f"**GitHub Status:** `{stage_out.get('github_status', 'unavailable')}` | "
                    f"**Sync Status:** `{stage_out.get('github_sync_status', 'unknown')}` | "
                    f"**Cache Hit:** `{stage_out.get('cache_hit', False)}`"
                )
            st.json(stage_out)
        else:
            st.markdown("**Stage Statuses**")
            st.json(data.get("stage_statuses") or {})
            st.write("**Quality Gate Outcome:**", data.get("quality_gate_outcome"))
            st.write(
                "**Definition of Done Satisfied:**",
                data.get("definition_of_done_satisfied"),
            )

    with tab_metrics:
        if result_bundle["kind"] == "stage":
            st.json(data.get("metrics") or {})
            st.markdown("**Provider**")
            st.json(data.get("provider") or {})
        else:
            st.write("**Total Execution Seconds:**", data.get("total_execution_seconds", 0.0))
            st.write("**Warnings:**", len(data.get("warnings") or []))
            for w in data.get("warnings") or []:
                st.markdown(f"- {w}")

    with tab_artifacts:
        artifacts = data.get("artifacts") or []
        st.write(f"**Produced Artifacts ({len(artifacts)})**")
        st.json(artifacts)

    with tab_raw:
        st.json(data)

    st.download_button(
        label="Download Result Artifact (JSON)",
        data=json.dumps(data, indent=2, ensure_ascii=False),
        file_name=f"{selected_target}_{str(data.get('run_id', 'run'))[:8]}.json",
        mime="application/json",
    )
    if Path(chosen_fixture_path).name:
        st.caption(f"Executed from allowlisted fixture: `{chosen_fixture_path}`")
