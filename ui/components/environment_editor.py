"""Streamlit editor for the repository .env configuration."""

from __future__ import annotations

import re
from pathlib import Path

import requests
import streamlit as st

from coding_agent.core.service_manager import (
    build_default_service_specs,
    resolve_python_executable,
    ServiceLifecycleManager,
)


@st.cache_data(ttl=5, show_spinner=False)
def _parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _category_for(key: str) -> str:
    upper = key.upper()
    if upper.startswith("JIRA_"):
        return "Jira"
    if upper.startswith("GITHUB_") or upper == "CAPSTONE_TARGET_REPO":
        return "GitHub"
    if upper.startswith("CONFLUENCE_"):
        return "Confluence"
    if upper.startswith(("LLM_", "OLLAMA_", "OPENAI_", "GOOGLE_", "GROQ_", "ANTHROPIC_")) or upper.endswith("_API_KEY") or upper.endswith("_API_TOKEN"):
        return "LLM Provider"
    if upper.startswith(("TARGET_", "GIT_", "ALLOW_")):
        return "Repository & Git"
    return "Execution & Logging"


def _write_env(path: Path, template_path: Path, values: dict[str, str]) -> None:
    lines = template_path.read_text(encoding="utf-8").splitlines() if template_path.exists() else []
    output: list[str] = []
    existing_keys: set[str] = set()

    for line in lines:
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            key = match.group(1)
            existing_keys.add(key)
            value = values.get(key, match.group(2).strip().strip('"').strip("'"))
            output.append(f"{key}={_format_env_value(value)}")
        else:
            output.append(line)

    for key, value in values.items():
        if key not in existing_keys:
            output.append(f"{key}={_format_env_value(value)}")

    path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")


def render_environment_editor(*, repo_root: Path) -> None:
    """Render a categorized editor for repository environment fields."""
    template_path = repo_root / ".env.example"
    env_path = repo_root / ".env"

    if not env_path.exists() and template_path.exists():
        env_path.write_text(template_path.read_text(encoding="utf-8"), encoding="utf-8")

    template_keys: list[str] = []
    if template_path.exists():
        for line in template_path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=", line)
            if match:
                template_keys.append(match.group(1))

    template_values = _parse_env(template_path)
    current_values = _parse_env(env_path)
    merged_values = {**template_values, **current_values}

    categories: dict[str, list[str]] = {}
    for key in template_keys:
        category = _category_for(key)
        categories.setdefault(category, []).append(key)

    with st.container(border=True):
        heading, close = st.columns([5, 1], vertical_alignment="center")
        heading.markdown("#### Environment Configuration")
        heading.caption("Update `.env`. Restart services after saving to apply configuration changes.")
        if close.button("Close", icon=":material/close:", key="home_env_close", width="stretch"):
            st.session_state.show_environment_editor = False
            st.rerun()

        category_names = list(categories)
        tabs = st.tabs(category_names)
        for tab, category in zip(tabs, category_names, strict=True):
            with tab:
                keys = categories[category]
                for index in range(0, len(keys), 2):
                    columns = st.columns(2)
                    for column, key in zip(columns, keys[index:index + 2], strict=False):
                        value = merged_values.get(key, "")
                        label = key.replace("_", " ").title()
                        sensitive = any(token in key.upper() for token in ("API_KEY", "TOKEN", "PASSWORD", "SECRET"))
                        if value.lower() in {"true", "false"}:
                            column.selectbox(
                                label,
                                options=["true", "false"],
                                index=0 if value.lower() == "true" else 1,
                                key=f"home_env_{key}",
                                help=key,
                            )
                        else:
                            column.text_input(
                                label,
                                value=value,
                                key=f"home_env_{key}",
                                type="password" if sensitive else "default",
                                help=key,
                            )

        st.divider()
        save_col, reset_col = st.columns(2)
        if save_col.button("Save Environment", type="primary", icon=":material/save:", key="home_env_save", width="stretch"):
            saved_values = dict(merged_values)
            for key in template_keys:
                widget_key = f"home_env_{key}"
                if widget_key in st.session_state:
                    saved_values[key] = str(st.session_state[widget_key])
            _write_env(env_path, template_path, saved_values)
            st.cache_data.clear()
            st.success("Environment saved to `.env`. Restart the services to apply the changes.")

        if reset_col.button("Reset from Template", icon=":material/restart_alt:", key="home_env_reset", width="stretch"):
            if template_path.exists():
                env_path.write_text(template_path.read_text(encoding="utf-8"), encoding="utf-8")
                st.cache_data.clear()
                st.warning("`.env` was reset from `.env.example`.")
                st.rerun()

        st.divider()
        manager = _backend_manager(repo_root)
        status_col, stop_col, start_col, restart_col = st.columns([2, 1, 1, 1])
        status_col.metric("Backend Service", _backend_status())

        if stop_col.button("Stop Backend", icon=":material/stop_circle:", key="home_env_stop_backend", width="stretch"):
            ok, detail = _stop_backend(repo_root)
            st.cache_data.clear()

        if start_col.button("Start Backend", type="primary", icon=":material/play_arrow:", key="home_env_start_backend", width="stretch"):
            ok, detail = _start_backend(repo_root)
            st.cache_data.clear()
            (st.success if ok else st.error)(detail or ("Backend started." if ok else "Backend could not be started."))

        if restart_col.button("Restart Backend", icon=":material/restart_alt:", key="home_env_restart_backend", width="stretch"):
            stop_ok, stop_detail = _stop_backend(repo_root)
            st.cache_data.clear()
            start_ok, start_detail = _start_backend(repo_root)
            if stop_ok and start_ok:
                st.success("Backend stopped and restarted successfully.")
            else:
                st.error(f"Stop: {stop_detail}\n\nStart: {start_detail}")


def _backend_manager(repo_root: Path) -> ServiceLifecycleManager:
    specs = build_default_service_specs(repo_root, python_exe=resolve_python_executable(repo_root))
    return ServiceLifecycleManager(repo_root=repo_root, service_specs=specs)


@st.cache_data(ttl=2, show_spinner=False)
def _backend_status() -> str:
    try:
        response = requests.get("http://127.0.0.1:8000/health", timeout=3)
        return "Running" if response.status_code == 200 else f"Unhealthy ({response.status_code})"
    except requests.RequestException:
        return "Stopped or Unreachable"


def _stop_backend(repo_root: Path) -> tuple[bool, str]:
    manager = _backend_manager(repo_root)
    ok, messages, _ = manager.stop_services(services=["backend"], force=True)
    return ok, "\n".join(messages)


def _start_backend(repo_root: Path) -> tuple[bool, str]:
    manager = _backend_manager(repo_root)
    ok, messages, _ = manager.start_services(services=["backend"], timeout_seconds=45)
    return ok, "\n".join(messages)


def _format_env_value(value: str) -> str:
    if not value:
        return ""
    if any(char in value for char in (" ", "#", ";", "=", '"', "'")):
        if '"' in value and "'" not in value:
            return f"'{value}'"
        if "'" in value and '"' not in value:
            return f'"{value}"'
        escaped = value.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'
    return value
