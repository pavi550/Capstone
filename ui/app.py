import csv
import io
import json
import os
import time
from datetime import datetime

import requests
import streamlit as st

from coding_agent.config import settings

# --------------------------------------------------
# Configuration
# --------------------------------------------------

API_BASE_URL = os.getenv(
    "PLANNING_API_BASE_URL",
    "http://127.0.0.1:8000",
).rstrip("/")
API_URL = os.getenv(
    "PLANNING_API_URL",
    f"{API_BASE_URL}/planning/from-text",
)

st.set_page_config(
    page_title="Enterprise Coding Agent",
    page_icon=":material/smart_toy:",
    layout="wide",
    initial_sidebar_state="expanded",
)


# --------------------------------------------------
# Session State
# --------------------------------------------------

if "planning_result" not in st.session_state:
    st.session_state.planning_result = None

if "ui_duration" not in st.session_state:
    st.session_state.ui_duration = 0.0

if "execution_history" not in st.session_state:
    st.session_state.execution_history = []

if "jira_issues" not in st.session_state:
    st.session_state.jira_issues = []

if "jira_preview" not in st.session_state:
    st.session_state.jira_preview = None

if "repo_context_snapshot" not in st.session_state:
    st.session_state.repo_context_snapshot = None


# --------------------------------------------------
# Utility Functions
# --------------------------------------------------


def extract_error_detail(exc: requests.RequestException) -> str:
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("detail"):
                return str(body["detail"])
        except ValueError:
            pass
    return str(exc)


def approval_error_message(exc: requests.RequestException) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return (
            "Could not reach FastAPI. Check that the backend is running, "
            "then retry the approval."
        )

    status_code = response.status_code
    if status_code == 404:
        return (
            "This plan's approval checkpoint was not found or has expired, "
            "possibly because FastAPI restarted. Generate a new implementation plan."
        )
    if status_code == 409:
        return (
            "This plan is no longer awaiting approval. A decision may already "
            "have been recorded; do not submit another decision."
        )
    if status_code == 422:
        return (
            "FastAPI rejected the approval request. Check the reviewer name, "
            "decision, and revision feedback."
        )
    if status_code == 502:
        return (
            "FastAPI could not resume the planning workflow. Check backend logs "
            "and confirm the approval status before retrying."
        )

    detail = extract_error_detail(exc)
    return f"Approval request failed (HTTP {status_code}): {detail}"


def parse_approval_response(response: requests.Response, thread_id: str) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise ValueError("FastAPI returned invalid JSON for the approval response.") from exc

    if not isinstance(body, dict):
        raise TypeError("FastAPI returned an invalid approval response.")
    if body.get("thread_id") != thread_id:
        raise ValueError("FastAPI returned a mismatched planning thread ID.")

    approval = body.get("approval")
    valid_statuses = {
        "pending",
        "approved",
        "rejected",
        "revision_requested",
        "not_requested",
    }
    if not isinstance(approval, dict) or approval.get("status") not in valid_statuses:
        raise ValueError("FastAPI returned an invalid approval status.")
    return approval


def record_planning_result(result: dict, ui_duration: float, fallback_title: str) -> None:
    st.session_state.planning_result = result
    st.session_state.ui_duration = ui_duration

    metrics = result.get("execution_metrics", {})
    req_title = result.get("requirement", {}).get("title") or fallback_title
    jira_ticket = result.get("jira_ticket") or {}

    st.session_state.execution_history.append(
        {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "jira_ticket": jira_ticket.get("key") or "-",
            "jira_url": jira_ticket.get("url") or "",
            "requirement": req_title,
            "configured_provider": settings.llm_provider,
            "configured_model": settings.llm_model,
            "total_seconds": metrics.get("total_execution_seconds", 0),
            "ui_seconds": round(ui_duration, 3),
            "analysis_seconds": metrics.get("requirement_analysis_seconds", 0),
            "breakdown_seconds": metrics.get("task_breakdown_seconds", 0),
            "planning_seconds": metrics.get("implementation_planning_seconds", 0),
        }
    )


def display_list(items: list[str]) -> None:
    if not items:
        st.caption("No items identified.")
        return

    for item in items:
        st.markdown(f"- {item}")


def render_repository_and_github_context(repo_ctx: dict | None) -> None:
    if not isinstance(repo_ctx, dict) or not repo_ctx:
        st.info(
            "No repository context attached to this result. Use the sidebar "
            "'Load Repo KB & GitHub Context' button or run a new plan to inspect it."
        )
        return

    status = str(repo_ctx.get("status", "unknown"))
    st.markdown("### Target Repository Knowledge Base")
    if repo_ctx.get("summary"):
        st.caption(repo_ctx["summary"])

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Indexed Files", int(repo_ctx.get("total_files_indexed") or 0))
    k2.metric("Source Files", int(repo_ctx.get("source_files_indexed") or 0))
    k3.metric("Test Files", int(repo_ctx.get("test_files_indexed") or 0))
    k4.metric("Test Methods", int(repo_ctx.get("test_methods_indexed") or 0))

    cache_label = "Hit" if repo_ctx.get("cache_hit") else "Miss / Rebuilt"
    st.write(
        f"**Status:** `{status}` | **Cache:** {cache_label} | "
        f"**Baseline Commit:** `{str(repo_ctx.get('baseline_commit') or 'unknown')[:12]}` | "
        f"**Fingerprint:** `{str(repo_ctx.get('working_tree_fingerprint') or 'unknown')[:16]}`"
    )
    langs = ", ".join(repo_ctx.get("languages") or []) or "Unknown"
    fws = ", ".join(repo_ctx.get("frameworks") or []) or "Unknown"
    builds = ", ".join(repo_ctx.get("build_systems") or []) or "Unknown"
    st.write(f"**Stack:** {langs} | **Frameworks:** {fws} | **Build:** {builds}")

    src_col, test_col = st.columns(2)
    with src_col:
        st.markdown("#### Relevant Source Files")
        display_list(repo_ctx.get("relevant_source_files") or [])
    with test_col:
        st.markdown("#### Relevant Test Files")
        display_list(repo_ctx.get("relevant_test_files") or [])

    if repo_ctx.get("coding_standards"):
        st.markdown("#### Coding Standards & Guidance")
        display_list(repo_ctx["coding_standards"])

    if repo_ctx.get("inferred_test_commands") or repo_ctx.get("documented_build_commands"):
        st.markdown("#### Build & Test Commands")
        display_list(
            (repo_ctx.get("documented_build_commands") or [])
            + (repo_ctx.get("inferred_test_commands") or [])
        )

    st.divider()
    st.markdown("### GitHub MCP Context")
    gh = repo_ctx.get("github_context")
    if not isinstance(gh, dict):
        st.info(
            "GitHub MCP context has not been refreshed for this cache yet. "
            "Click 'Refresh Live GitHub MCP' in the sidebar to query remote GitHub state."
        )
    else:
        g1, g2, g3, g4 = st.columns(4)
        g1.metric("GitHub Status", str(gh.get("status", "unavailable")).title())
        g2.metric("MCP Connection", str(gh.get("mcp_connection_status", "unavailable")).title())
        g3.metric(
            "Sync Status",
            str(gh.get("synchronization_status", "unknown")).replace("_", " ").title(),
        )
        g4.metric("MCP Tools", len(gh.get("available_mcp_tools") or []))

        for label, key in (
            ("Target Repository", "target_repository"),
            ("Framework Repository", "framework_repository"),
            ("Upstream Repository", "upstream_repository"),
        ):
            ident = gh.get(key)
            if isinstance(ident, dict) and ident.get("owner") and ident.get("name"):
                full_name = f"{ident['owner']}/{ident['name']}"
                url = ident.get("url")
                link = f"[{full_name}]({url})" if url else full_name
                st.write(f"**{label}:** {link}")

        st.write(
            f"**Default Branch:** `{gh.get('default_branch') or 'unknown'}` | "
            f"**Local Branch:** `{gh.get('local_branch') or 'n/a'}` | "
            f"**Remote Branch:** `{gh.get('remote_branch') or 'n/a'}` | "
            f"**Working Tree:** `{gh.get('working_tree_status') or 'unknown'}`"
        )

        if gh.get("available_mcp_tools"):
            st.write(
                "**Discovered Read-Only MCP Tools:** "
                + ", ".join(f"`{t}`" for t in gh["available_mcp_tools"])
            )

        commits = gh.get("recent_commits") or []
        if commits:
            st.markdown("#### Recent Remote Commits")
            for commit in commits[:5]:
                if isinstance(commit, dict):
                    sha = str(commit.get("sha") or "")[:8]
                    msg = str(commit.get("message") or "").splitlines()[0]
                    author = commit.get("author") or "unknown"
                    st.markdown(f"- `{sha}` {msg} *(by {author})*")

        prs = gh.get("pull_requests") or []
        if prs:
            st.markdown("#### Open Pull Requests")
            for pr in prs[:5]:
                if isinstance(pr, dict):
                    num = pr.get("number", "")
                    pr_title = pr.get("title", "")
                    pr_url = pr.get("url")
                    item_md = f"[#{num} {pr_title}]({pr_url})" if pr_url else f"#{num} {pr_title}"
                    st.markdown(f"- {item_md} (`{pr.get('state', 'open')}`)")

        if gh.get("errors"):
            st.error("GitHub MCP Errors:\n" + "\n".join(f"- {e}" for e in gh["errors"]))
        if gh.get("warnings"):
            st.warning("GitHub MCP Warnings:\n" + "\n".join(f"- {w}" for w in gh["warnings"]))

    if repo_ctx.get("warnings"):
        with st.expander(f"Repository Context Warnings ({len(repo_ctx['warnings'])})"):
            display_list(repo_ctx["warnings"])


def seconds(value: float | None) -> str:
    return f"{float(value or 0):.2f}s"


def rows_to_csv(rows: list[dict]) -> str:
    if not rows:
        return ""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def rows_to_markdown_table(rows: list[dict]) -> str:
    if not rows:
        return ""
    headers = [h for h in rows[0] if h != "jira_url"]
    header_line = "| " + " | ".join(headers) + " |"
    sep_line = "| " + " | ".join("---" for _ in headers) + " |"
    body_lines = []
    for row in rows:
        cells = []
        for h in headers:
            if h == "jira_ticket" and row.get("jira_url") and row.get("jira_ticket") != "-":
                key = str(row["jira_ticket"]).replace("|", "\\|")
                url = str(row["jira_url"]).replace("|", "\\|")
                cells.append(f"[{key}]({url})")
            else:
                cells.append(str(row.get(h, "")).replace("|", "\\|"))
        body_lines.append("| " + " | ".join(cells) + " |")
    return "\n".join([header_line, sep_line, *body_lines])


# --------------------------------------------------
# Sidebar
# --------------------------------------------------

with st.sidebar:
    st.title(":material/smart_toy: Coding Agent")

    st.markdown("### Capstone Project")
    st.caption(
        "Coding Agents in Enterprise SDLC: "
        "Guardrails, Review Load and Real Productivity"
    )

    st.divider()

    st.markdown("### Technology Stack")

    st.write("**Backend:** FastAPI")
    st.write("**Orchestration:** LangGraph")
    st.write("**LLM Framework:** LangChain")
    st.write(f"**Configured LLM Provider:** {settings.llm_provider}")
    st.write(f"**Configured Model:** {settings.llm_model}")
    fallback_providers = getattr(settings, "llm_fallback_providers", "")
    if fallback_providers:
        st.write(f"**Fallback Providers:** {fallback_providers}")
    jira_ready = bool(
        getattr(settings, "jira_base_url", "")
        and getattr(settings, "jira_email", "")
        and getattr(settings, "jira_api_token", "")
    )
    st.write(f"**Jira Integration:** {'Configured' if jira_ready else 'Not configured'}")
    target_repo_display = (
        getattr(settings, "target_repo_path", "")
        or getattr(settings, "capstone_target_repo", "")
        or "repos/spring-petclinic"
    )
    st.write(f"**Target Repository:** `{target_repo_display}`")
    st.write("**Frontend:** Streamlit")

    st.divider()

    st.markdown("### Repository & GitHub MCP")
    refresh_github_on_plan = st.checkbox(
        "Refresh live GitHub MCP during planning",
        value=False,
        help="When unchecked, planning uses the cached Knowledge Base and GitHub sidecar.",
    )
    if st.button("Load Repo KB & GitHub Context", width="stretch"):
        try:
            with st.spinner("Loading cached Repository Knowledge Base and GitHub sidecar..."):
                res = requests.get(
                    f"{API_BASE_URL}/planning/repository-context",
                    params={"refresh_kb": False, "refresh_github": False},
                    timeout=60,
                )
                res.raise_for_status()
                st.session_state.repo_context_snapshot = res.json()
        except requests.RequestException as exc:
            st.error(f"Could not load repository context: {extract_error_detail(exc)}")

    if st.button("Refresh Live GitHub MCP", width="stretch"):
        try:
            with st.spinner("Refreshing Knowledge Base and querying GitHub MCP server..."):
                res = requests.get(
                    f"{API_BASE_URL}/planning/repository-context",
                    params={"refresh_kb": False, "refresh_github": True},
                    timeout=90,
                )
                res.raise_for_status()
                st.session_state.repo_context_snapshot = res.json()
        except requests.RequestException as exc:
            st.error(f"Could not refresh GitHub MCP context: {extract_error_detail(exc)}")

    st.divider()

    st.markdown("### Current Milestone")
    st.info(
        "Repository-Aware Planning, HIL Approval & GitHub MCP Integration"
    )

    if st.button("Clear Current Results", width="stretch"):
        st.session_state.planning_result = None
        st.session_state.ui_duration = 0.0
        st.session_state.jira_preview = None
        st.session_state.repo_context_snapshot = None
        st.rerun()


# --------------------------------------------------
# Application Header
# --------------------------------------------------

st.title("Enterprise Coding Agent")
st.caption(
    "AI-Powered Requirement Analysis, "
    "Task Breakdown and Implementation Planning"
)

st.divider()


# --------------------------------------------------
# Requirement Input
# --------------------------------------------------

st.subheader("1. Requirement Input")

input_mode = (
    st.segmented_control(
        "Requirement source",
        options=["From Jira Ticket", "Manual Text Input"],
        default="From Jira Ticket",
    )
    or "From Jira Ticket"
)

if input_mode == "From Jira Ticket":
    col_key, col_load = st.columns([2, 1], vertical_alignment="bottom")

    selected_key = ""
    if st.session_state.jira_issues:
        options = [
            f"{item['key']} — ({item['issue_type']} | {item['status']}) {item['summary']}"
            for item in st.session_state.jira_issues
        ]
        chosen = st.selectbox("Select an open Jira ticket", options=options)
        selected_key = chosen.split(" — ", 1)[0].strip()

    with col_key:
        issue_key = (
            st.text_input(
                "Jira issue key",
                value=selected_key or "CP-2",
                placeholder="CP-2",
            )
            .strip()
            .upper()
        )

    with col_load:
        if st.button("Load Open Jira Tickets", width="stretch"):
            try:
                with st.spinner("Fetching open Jira tickets..."):
                    res = requests.get(f"{API_BASE_URL}/planning/jira/issues", timeout=30)
                    res.raise_for_status()
                    st.session_state.jira_issues = res.json()
                if not st.session_state.jira_issues:
                    st.info("No open Jira tickets found.")
                else:
                    st.rerun()
            except requests.RequestException as exc:
                st.error(f"Could not load Jira tickets: {extract_error_detail(exc)}")

    col_preview, col_run = st.columns(2)
    preview_clicked = col_preview.button(
        "Preview Jira Ticket",
        width="stretch",
    )
    run_jira_clicked = col_run.button(
        "Fetch from Jira & Generate Plan",
        type="primary",
        width="stretch",
    )

    if preview_clicked:
        if not issue_key:
            st.error("Enter a Jira issue key such as CP-2.")
        else:
            try:
                with st.spinner(f"Fetching {issue_key} from Jira..."):
                    res = requests.get(
                        f"{API_BASE_URL}/planning/jira/issues/{issue_key}",
                        timeout=30,
                    )
                    res.raise_for_status()
                    st.session_state.jira_preview = res.json()
            except requests.RequestException as exc:
                st.error(f"Failed to fetch {issue_key}: {extract_error_detail(exc)}")

    if st.session_state.jira_preview:
        preview = st.session_state.jira_preview
        with st.expander(f"Jira Preview: {preview.get('title', '')}", expanded=True):
            st.markdown("**Description**")
            st.write(preview.get("description", ""))
            st.markdown("**Extracted Acceptance Criteria**")
            display_list(preview.get("acceptance_criteria", []))
            st.markdown("**Extracted Testing Criteria**")
            display_list(preview.get("testing_criteria", []))

    if run_jira_clicked:
        if not issue_key:
            st.error("Enter a Jira issue key such as CP-2.")
        else:
            st.session_state.planning_result = None
            try:
                start_time = time.perf_counter()
                with st.spinner(
                    f"Fetching {issue_key} from Jira and running LangGraph agents..."
                ):
                    response = requests.post(
                        f"{API_BASE_URL}/planning/from-jira/{issue_key}",
                        params={"refresh_github": refresh_github_on_plan},
                        timeout=600,
                    )
                    response.raise_for_status()
                    result = response.json()

                ui_duration = time.perf_counter() - start_time
                record_planning_result(result, ui_duration, issue_key)
                st.success(
                    f"Fetched {issue_key} from Jira and generated implementation plan!"
                )
            except requests.Timeout:
                st.error(
                    "The planning request timed out. "
                    "Check the configured LLM provider and FastAPI logs."
                )
            except requests.RequestException as exc:
                st.error(f"FastAPI request failed: {extract_error_detail(exc)}")
            except ValueError as exc:
                st.error(f"Invalid JSON response: {exc}")

else:
    with st.form("requirement_form"):
        title = st.text_input(
            "Requirement title",
            placeholder="Implement Pet Vaccination Record Tracking & Expiry Reminder Alerts",
        )

        description = st.text_area(
            "Requirement description",
            height=160,
            placeholder=(
                "Describe the software requirement, "
                "business objective and expected behavior..."
            ),
        )

        acceptance = st.text_area(
            "Acceptance criteria (one per line)",
            height=130,
            placeholder=(
                "API accepts patient identifier\n"
                "API returns observations in JSON\n"
                "API requires authentication"
            ),
        )

        testing = st.text_area(
            "Testing criteria (one per line)",
            height=130,
            placeholder=(
                "Verify valid input\n"
                "Verify invalid input\n"
                "Verify existing functionality"
            ),
        )

        jira_col1, jira_col2, jira_col3 = st.columns([2, 1, 1], vertical_alignment="bottom")
        with jira_col1:
            create_jira = st.checkbox(
                "Create Jira ticket automatically",
                value=jira_ready,
                help="Creates a Jira issue before running planning so this run can be tracked.",
            )
        with jira_col2:
            jira_project = st.text_input(
                "Jira project key",
                value=getattr(settings, "jira_project_key", "CP") or "CP",
                placeholder="CP",
            ).strip().upper()
        with jira_col3:
            jira_issue_type = st.text_input(
                "Jira issue type",
                value=getattr(settings, "jira_issue_type", "Task") or "Task",
                placeholder="Task",
            ).strip()

        submitted = st.form_submit_button(
            "Analyze Requirement & Generate Plan",
            type="primary",
            width="stretch",
        )

    if submitted:
        if not title.strip() or not description.strip():
            st.error("Requirement title and description are mandatory.")
        else:
            payload = {
                "title": title.strip(),
                "description": description.strip(),
                "acceptance_criteria": [
                    item.strip()
                    for item in acceptance.splitlines()
                    if item.strip()
                ],
                "testing_criteria": [
                    item.strip()
                    for item in testing.splitlines()
                    if item.strip()
                ],
                "create_jira_ticket": create_jira,
                "jira_project_key": jira_project or None,
                "jira_issue_type": jira_issue_type or None,
            }

            st.session_state.planning_result = None

            try:
                start_time = time.perf_counter()

                spinner_msg = (
                    "Creating Jira ticket and running LangGraph agents..."
                    if create_jira
                    else "LangGraph agents are analyzing the requirement..."
                )
                with st.spinner(spinner_msg):
                    response = requests.post(
                        API_URL,
                        params={"refresh_github": refresh_github_on_plan},
                        json=payload,
                        timeout=600,
                    )
                    response.raise_for_status()
                    result = response.json()

                ui_duration = time.perf_counter() - start_time
                record_planning_result(result, ui_duration, title.strip())

                created_jira = result.get("jira_ticket") or {}
                if created_jira.get("key"):
                    st.success(
                        f"Created Jira ticket {created_jira['key']} and generated "
                        "implementation plan successfully!"
                    )
                else:
                    st.success(
                        "Requirement analyzed and implementation plan generated successfully!"
                    )

            except requests.Timeout:
                st.error(
                    "The planning request timed out. "
                    "Check the configured LLM provider and FastAPI logs."
                )

            except requests.RequestException as exc:
                st.error(f"FastAPI request failed: {extract_error_detail(exc)}")

            except ValueError as exc:
                st.error(f"Invalid JSON response: {exc}")


# --------------------------------------------------
# Standalone Repository & GitHub MCP Context Snapshot
# --------------------------------------------------

if st.session_state.repo_context_snapshot is not None:
    st.divider()
    with st.expander("Repository Knowledge Base & GitHub MCP Snapshot", expanded=True):
        render_repository_and_github_context(st.session_state.repo_context_snapshot)


# --------------------------------------------------
# Results
# --------------------------------------------------

result = st.session_state.planning_result

if result is not None:
    submitted_req = result.get("requirement", {})
    jira_ticket = result.get("jira_ticket") or {}
    repo_context = result.get("repository_context") or st.session_state.repo_context_snapshot
    analysis = result.get("analysis", {})
    breakdown = result.get("breakdown", {})
    plan = result.get("plan", {})
    metrics = result.get("execution_metrics", {})

    st.divider()

    if jira_ticket.get("key"):
        action_label = "Jira Ticket Created" if jira_ticket.get("created") else "Linked Jira Ticket"
        ticket_link = (
            f"[{jira_ticket['key']}]({jira_ticket['url']})"
            if jira_ticket.get("url")
            else jira_ticket["key"]
        )
        st.info(f"**{action_label}:** {ticket_link} — {submitted_req.get('title', '')}")

    st.subheader("2. Execution Metrics")

    total_seconds = float(metrics.get("total_execution_seconds", 0) or 0)
    analysis_seconds = float(metrics.get("requirement_analysis_seconds", 0) or 0)
    repo_context_seconds = float(metrics.get("repository_context_seconds", 0) or 0)
    breakdown_seconds = float(metrics.get("task_breakdown_seconds", 0) or 0)
    planning_seconds = float(metrics.get("implementation_planning_seconds", 0) or 0)

    col1, col2, col3, col4, col5, col6 = st.columns(6)

    col1.metric("Backend Execution", seconds(total_seconds))
    col2.metric("Requirement Analysis", seconds(analysis_seconds))
    col3.metric("Repository Context", seconds(repo_context_seconds))
    col4.metric("Task Breakdown", seconds(breakdown_seconds))
    col5.metric("Implementation Planning", seconds(planning_seconds))
    col6.metric("UI Response Time", seconds(st.session_state.ui_duration))

    st.caption(
        "Backend execution time is measured by FastAPI. "
        "UI response time includes the HTTP round trip."
    )

    st.markdown("#### Agent Execution Time Breakdown")

    st.echarts_chart(
        {
            "tooltip": {"trigger": "axis", "formatter": "{b}: {c}s"},
            "xAxis": {
                "type": "category",
                "data": [
                    "Requirement Analysis",
                    "Repository Context",
                    "Task Breakdown",
                    "Implementation Planning",
                ],
            },
            "yAxis": {"type": "value", "name": "Seconds"},
            "series": [
                {
                    "type": "bar",
                    "data": [
                        analysis_seconds,
                        repo_context_seconds,
                        breakdown_seconds,
                        planning_seconds,
                    ],
                    "label": {"show": True, "position": "top", "formatter": "{c}s"},
                }
            ],
        },
        alt="Execution duration in seconds for Requirement Analysis, Repository Context, Task Breakdown, and Implementation Planning",
    )

    st.divider()

    # --------------------------------------------------
    # Analysis, Tasks and Plan Tabs
    # --------------------------------------------------

    st.subheader("3. Requirement Analysis & Planning")

    tab_input, tab_repo, tab1, tab2, tab3, tab4 = st.tabs(
        [
            "Submitted Requirement",
            "Repository & GitHub Context",
            "Requirement Analysis",
            "Task Breakdown",
            "Implementation Plan",
            "Raw JSON",
        ]
    )

    with tab_input:
        if jira_ticket.get("key"):
            ticket_md = (
                f"[{jira_ticket['key']}]({jira_ticket['url']})"
                if jira_ticket.get("url")
                else jira_ticket["key"]
            )
            st.markdown(f"**Jira Reference:** {ticket_md}")

        st.markdown("### Requirement Title")
        st.write(submitted_req.get("title", ""))

        st.markdown("### Requirement Description")
        st.write(submitted_req.get("description", ""))

        st.markdown("### Acceptance Criteria")
        display_list(submitted_req.get("acceptance_criteria", []))

        st.markdown("### Testing Criteria")
        display_list(submitted_req.get("testing_criteria", []))

    with tab_repo:
        render_repository_and_github_context(repo_context)

    with tab1:
        st.markdown("### Requirement Summary")
        st.write(analysis.get("summary", ""))

        st.markdown("### Functional Requirements")
        display_list(analysis.get("functional_requirements", []))

        st.markdown("### Non-Functional Requirements")
        display_list(analysis.get("non_functional_requirements", []))

        st.markdown("### Ambiguities")
        display_list(analysis.get("ambiguities", []))

        st.markdown("### Assumptions")
        display_list(analysis.get("assumptions", []))

        st.markdown("### Clarification Questions")
        display_list(analysis.get("clarification_questions", []))

        st.markdown("### Testing Requirements")
        display_list(analysis.get("testing_requirements", []))

        st.markdown("### Testing Gaps")
        display_list(analysis.get("testing_gaps", []))

    with tab2:
        tasks = breakdown.get("tasks", [])
        st.metric("Total Development Tasks", len(tasks))

        for task in tasks:
            task_id = task.get("task_id", "")
            task_title = task.get("title", "")

            with st.expander(f"{task_id} — {task_title}", expanded=True):
                st.write(task.get("description", ""))
                dependencies = task.get("dependencies", [])
                st.write(
                    "**Dependencies:**",
                    ", ".join(dependencies) if dependencies else "None",
                )

    with tab3:
        st.markdown("### Technical Approach")
        st.write(plan.get("technical_approach", ""))

        sections = [
            ("Architecture Changes", "architecture_changes"),
            ("Implementation Steps", "implementation_steps"),
            ("Testing Strategy", "testing_strategy"),
            ("Security Considerations", "security_considerations"),
            ("Technical Risks", "risks"),
        ]

        for heading, key in sections:
            st.markdown(f"### {heading}")
            display_list(plan.get(key, []))

    with tab4:
        st.json(result)

    # --------------------------------------------------
    # Human approval gate
    # --------------------------------------------------

    st.divider()
    st.subheader("4. Implementation Plan Approval")
    approval = result.get("approval")
    if not isinstance(approval, dict):
        approval = {}
    approval_status = approval.get("status", "not_requested")
    thread_id = result.get("thread_id")
    thread_id_is_valid = isinstance(thread_id, str) and bool(thread_id.strip())

    st.write(
        "**Jira ticket:**",
        jira_ticket.get("key") if jira_ticket.get("key") else "Not linked",
    )
    st.write("**Current approval status:**", approval_status.replace("_", " ").title())
    st.write(
        "**Approval requested:**",
        approval.get("requested_at") or "Not available",
    )
    st.write("**Revision count:**", approval.get("revision_count", 0))
    approval_reviewer = approval.get("reviewer")
    reviewer_suffix = f" by {approval_reviewer}" if approval_reviewer else ""

    if approval_status == "pending" and thread_id_is_valid:
        reviewer_key = f"approval_reviewer_{thread_id}"
        comments_key = f"approval_comments_{thread_id}"
        reviewer = st.text_input("Reviewer name", key=reviewer_key)
        review_comments = st.text_area(
            "Review comments",
            key=comments_key,
            placeholder="Optional for approval or rejection; required for a revision request.",
        )

        go_col, revise_col, no_go_col = st.columns(3)
        go_clicked = go_col.button(
            "GO — Approve",
            type="primary",
            key=f"approval_go_{thread_id}",
            width="stretch",
        )
        revise_clicked = revise_col.button(
            "Request Revision",
            key=f"approval_revise_{thread_id}",
            width="stretch",
        )
        no_go_clicked = no_go_col.button(
            "NO GO — Reject",
            key=f"approval_reject_{thread_id}",
            width="stretch",
        )

        selected_decision = (
            "approve" if go_clicked
            else "revise" if revise_clicked
            else "reject" if no_go_clicked
            else None
        )

        if selected_decision == "revise" and not review_comments.strip():
            st.error("Enter review comments before requesting a revision.")
        elif selected_decision:
            request_payload = {
                "decision": selected_decision,
                "feedback": review_comments.strip(),
                "reviewer": reviewer.strip() or None,
            }
            approval_url = (
                f"{API_BASE_URL}/planning/"
                f"{requests.utils.quote(thread_id.strip(), safe='')}/approval"
            )
            try:
                with st.spinner("Recording your plan review..."):
                    response = requests.post(
                        approval_url,
                        json=request_payload,
                        timeout=60,
                    )
                    response.raise_for_status()
                    updated_approval = parse_approval_response(response, thread_id)
                    expected_status = {
                        "approve": "approved",
                        "reject": "rejected",
                        "revise": "revision_requested",
                    }[selected_decision]
                    if updated_approval["status"] != expected_status:
                        raise ValueError(
                            "FastAPI returned an approval status that does not "
                            "match the submitted decision."
                        )

                updated_result = dict(result)
                updated_result["thread_id"] = thread_id
                updated_result["approval"] = updated_approval
                st.session_state.planning_result = updated_result
                st.rerun()
            except requests.Timeout:
                st.error(
                    "The approval request timed out. Its outcome is unconfirmed; "
                    "check FastAPI logs before retrying."
                )
            except requests.RequestException as exc:
                st.error(approval_error_message(exc))
            except (TypeError, ValueError) as exc:
                st.error(str(exc))
    elif approval_status == "pending":
        st.warning(
            "This plan is pending approval but has no valid thread ID. "
            "Generate a new implementation plan to create an approval checkpoint."
        )
    elif approval_status == "approved":
        st.success(f"Plan approved{reviewer_suffix}.")
        if approval.get("feedback"):
            st.write("**Review comments:**", approval["feedback"])
    elif approval_status == "rejected":
        st.warning(f"Plan rejected{reviewer_suffix}.")
        if approval.get("feedback"):
            st.write("**Review comments:**", approval["feedback"])
    elif approval_status == "revision_requested":
        st.info(
            f"Revision requested{reviewer_suffix}. "
            "Automatic plan regeneration is not available yet."
        )
        if approval.get("feedback"):
            st.write("**Revision feedback:**", approval["feedback"])
    else:
        st.info(
            "This result has no active approval checkpoint (for example, it may "
            "pre-date approval support). Generate a new plan to request approval."
        )

    # --------------------------------------------------
    # Export
    # --------------------------------------------------

    st.divider()

    st.subheader("5. Export Results")

    st.download_button(
        label="Download Implementation Plan (JSON)",
        data=json.dumps(result, indent=2, ensure_ascii=False),
        file_name="implementation_plan.json",
        mime="application/json",
    )


# --------------------------------------------------
# Execution History
# --------------------------------------------------

if st.session_state.execution_history:
    st.divider()

    st.subheader("6. Execution History")

    st.markdown(rows_to_markdown_table(st.session_state.execution_history))

    st.download_button(
        label="Download Execution Metrics (CSV)",
        data=rows_to_csv(st.session_state.execution_history),
        file_name="agent_execution_metrics.csv",
        mime="text/csv",
    )

    st.caption(
        "History is stored only in the current Streamlit "
        "session. Download the CSV to retain these results."
    )
