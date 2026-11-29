
import json
import os
import time
from datetime import datetime

import pandas as pd
import requests
import streamlit as st

from coding_agent.config import settings
# --------------------------------------------------
# Configuration
# --------------------------------------------------

API_URL = os.getenv(
    "PLANNING_API_URL",
    "http://127.0.0.1:8000/planning/from-text",
)

st.set_page_config(
    page_title="Enterprise Coding Agent",
    page_icon="🤖",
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


# --------------------------------------------------
# Utility Functions
# --------------------------------------------------

def display_list(items):
    if not items:
        st.caption("No items identified.")
        return

    for item in items:
        st.markdown(f"- {item}")


def seconds(value):
    return f"{float(value or 0):.2f}s"


def build_metrics_dataframe(metrics):
    return pd.DataFrame(
        [
            {
                "Agent": "Requirement Analysis",
                "Seconds": metrics.get(
                    "requirement_analysis_seconds", 0
                ),
            },
            {
                "Agent": "Task Breakdown",
                "Seconds": metrics.get(
                    "task_breakdown_seconds", 0
                ),
            },
            {
                "Agent": "Implementation Planning",
                "Seconds": metrics.get(
                    "implementation_planning_seconds", 0
                ),
            },
        ]
    )


# --------------------------------------------------
# Sidebar
# --------------------------------------------------

with st.sidebar:
    st.title("🤖 Coding Agent")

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
    # dynamic LLM provider and model
    st.write(f"**Configured LLM Provider:** {settings.llm_provider}")
    st.write(f"**Configured Model:** {settings.llm_model}")

    st.write("**Frontend:** Streamlit")

    st.divider()

    st.markdown("### Current Milestone")
    st.info(
        "MVP 1: Requirement Understanding "
        "and Implementation Planning"
    )

    if st.button("Clear Current Results"):
        st.session_state.planning_result = None
        st.session_state.ui_duration = 0.0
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

with st.form("requirement_form"):

    title = st.text_input(
        "Requirement Title",
        placeholder="Patient Observation API",
    )

    description = st.text_area(
        "Requirement Description",
        height=160,
        placeholder=(
            "Describe the software requirement, "
            "business objective and expected behavior..."
        ),
    )

    acceptance = st.text_area(
        "Acceptance Criteria (one per line)",
        height=130,
        placeholder=(
            "API accepts patient identifier\n"
            "API returns observations in JSON\n"
            "API requires authentication"
        ),
    )

    submitted = st.form_submit_button(
        "Analyze Requirement & Generate Plan",
        type="primary",
        use_container_width=True,
    )


# --------------------------------------------------
# Call FastAPI Backend
# --------------------------------------------------

if submitted:

    if not title.strip() or not description.strip():
        st.error(
            "Requirement title and description are mandatory."
        )

    else:
        payload = {
            "title": title.strip(),
            "description": description.strip(),
            "acceptance_criteria": [
                item.strip()
                for item in acceptance.splitlines()
                if item.strip()
            ],
        }

        st.session_state.planning_result = None

        try:
            start_time = time.perf_counter()

            with st.spinner(
                "LangGraph agents are analyzing the requirement..."
            ):
                response = requests.post(
                    API_URL,
                    json=payload,
                    timeout=600,
                )
                response.raise_for_status()

                result = response.json()

            ui_duration = time.perf_counter() - start_time

            st.session_state.planning_result = result
            st.session_state.ui_duration = ui_duration

            metrics = result.get("execution_metrics", {})

            st.session_state.execution_history.append(
                {
                    "timestamp": datetime.now().isoformat(),
                    "requirement": title.strip(),
                    "configured_provider": settings.llm_provider,
                    "configured_model": settings.llm_model,
                    "total_seconds": metrics.get(
                        "total_execution_seconds", 0
                    ),
                    "ui_seconds": round(ui_duration, 3),
                    "analysis_seconds": metrics.get(
                        "requirement_analysis_seconds", 0
                    ),
                    "breakdown_seconds": metrics.get(
                        "task_breakdown_seconds", 0
                    ),
                    "planning_seconds": metrics.get(
                        "implementation_planning_seconds", 0
                    ),
                }
            )

            st.success(
                "Requirement analyzed and implementation "
                "plan generated successfully!"
            )

        except requests.Timeout:
            st.error(
                "The planning request timed out. "
                "Check the configured LLM provider and FastAPI logs."
            )

        except requests.RequestException as exc:
            st.error(f"FastAPI request failed: {exc}")

        except ValueError as exc:
            st.error(f"Invalid JSON response: {exc}")


# --------------------------------------------------
# Results
# --------------------------------------------------

result = st.session_state.planning_result

if result is not None:

    analysis = result.get("analysis", {})
    breakdown = result.get("breakdown", {})
    plan = result.get("plan", {})
    metrics = result.get("execution_metrics", {})

    st.divider()

    st.subheader("2. Execution Metrics")

    total_seconds = metrics.get(
        "total_execution_seconds", 0
    )

    analysis_seconds = metrics.get(
        "requirement_analysis_seconds", 0
    )

    breakdown_seconds = metrics.get(
        "task_breakdown_seconds", 0
    )

    planning_seconds = metrics.get(
        "implementation_planning_seconds", 0
    )

    col1, col2, col3, col4, col5 = st.columns(5)

    col1.metric(
        "Backend Execution",
        seconds(total_seconds),
    )

    col2.metric(
        "Requirement Analysis",
        seconds(analysis_seconds),
    )

    col3.metric(
        "Task Breakdown",
        seconds(breakdown_seconds),
    )

    col4.metric(
        "Implementation Planning",
        seconds(planning_seconds),
    )

    col5.metric(
        "UI Response Time",
        seconds(st.session_state.ui_duration),
    )

    st.caption(
        "Backend execution time is measured by FastAPI. "
        "UI response time includes the HTTP round trip."
    )

    st.markdown("#### Agent Execution Time Breakdown")

    metrics_df = build_metrics_dataframe(metrics)

    st.bar_chart(
        metrics_df.set_index("Agent"),
        y="Seconds",
        y_label="Execution Time (seconds)",
    )

    st.divider()

    # --------------------------------------------------
    # Analysis, Tasks and Plan Tabs
    # --------------------------------------------------

    st.subheader("3. Requirement Analysis & Planning")

    tab1, tab2, tab3, tab4 = st.tabs(
        [
            "Requirement Analysis",
            "Task Breakdown",
            "Implementation Plan",
            "Raw JSON",
        ]
    )

    # Requirement Analysis
    with tab1:
        st.markdown("### Requirement Summary")
        st.write(analysis.get("summary", ""))

        st.markdown("### Functional Requirements")
        display_list(
            analysis.get("functional_requirements", [])
        )

        st.markdown("### Non-Functional Requirements")
        display_list(
            analysis.get("non_functional_requirements", [])
        )

        st.markdown("### Ambiguities")
        display_list(
            analysis.get("ambiguities", [])
        )

        st.markdown("### Assumptions")
        display_list(
            analysis.get("assumptions", [])
        )

        st.markdown("### Clarification Questions")
        display_list(
            analysis.get("clarification_questions", [])
        )

    # Task Breakdown
    with tab2:
        tasks = breakdown.get("tasks", [])

        st.metric("Total Development Tasks", len(tasks))

        for task in tasks:
            task_id = task.get("task_id", "")
            task_title = task.get("title", "")

            with st.expander(
                f"{task_id} — {task_title}",
                expanded=True,
            ):
                st.write(
                    task.get("description", "")
                )

                dependencies = task.get(
                    "dependencies", []
                )

                st.write(
                    "**Dependencies:**",
                    ", ".join(dependencies)
                    if dependencies else "None",
                )

    # Implementation Plan
    with tab3:
        st.markdown("### Technical Approach")
        st.write(
            plan.get("technical_approach", "")
        )

        sections = [
            (
                "Architecture Changes",
                "architecture_changes",
            ),
            (
                "Implementation Steps",
                "implementation_steps",
            ),
            (
                "Testing Strategy",
                "testing_strategy",
            ),
            (
                "Security Considerations",
                "security_considerations",
            ),
            (
                "Technical Risks",
                "risks",
            ),
        ]

        for heading, key in sections:
            st.markdown(f"### {heading}")
            display_list(plan.get(key, []))

    # Raw JSON
    with tab4:
        st.json(result)

    # --------------------------------------------------
    # Export
    # --------------------------------------------------

    st.divider()

    st.subheader("4. Export Results")

    st.download_button(
        label="Download Implementation Plan (JSON)",
        data=json.dumps(
            result,
            indent=2,
            ensure_ascii=False,
        ),
        file_name="implementation_plan.json",
        mime="application/json",
    )


# --------------------------------------------------
# Execution History
# --------------------------------------------------

if st.session_state.execution_history:

    st.divider()

    st.subheader("5. Execution History")

    history_df = pd.DataFrame(
        st.session_state.execution_history
    )

    st.dataframe(
        history_df,
        use_container_width=True,
        hide_index=True,
    )

    st.download_button(
        label="Download Execution Metrics (CSV)",
        data=history_df.to_csv(index=False),
        file_name="agent_execution_metrics.csv",
        mime="text/csv",
    )

    st.caption(
        "History is stored only in the current Streamlit "
        "session. Download the CSV to retain these results."
    )
