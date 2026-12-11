#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
if [[ -f "${REPO_ROOT}/.env.example" && ! -f "${REPO_ROOT}/.env" ]]; then
    echo "Creating .env from .env.example..."
    cp "${REPO_ROOT}/.env.example" "${REPO_ROOT}/.env"
fi

VENV_PATH="${REPO_ROOT}/.venv"
PYTHON_EXE="${VENV_PATH}/bin/python"
SKIP_INSTALL=false
RECREATE_VENV=false
SERVICE_ARGS=()

for ARG in "$@"; do
    case "${ARG}" in
        --skip-install) SKIP_INSTALL=true ;;
        --recreate-venv) RECREATE_VENV=true ;;
        *) SERVICE_ARGS+=("${ARG}") ;;
    esac
done

resolve_python() {
    local candidates=()

    if [[ -n "${CAPSTONE_PYTHON:-}" ]]; then
        candidates+=("${CAPSTONE_PYTHON}")
    else
        candidates+=(python3.13 python3.12 python3.11 python3 python)
    fi

    local candidate version
    for candidate in "${candidates[@]}"; do
        if command -v "${candidate}" >/dev/null 2>&1 || [[ -x "${candidate}" ]]; then
            version="$("${candidate}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
            if [[ "${version}" =~ ^([0-9]+)\.([0-9]+)$ ]] \
                && (( BASH_REMATCH[1] > 3 || (BASH_REMATCH[1] == 3 && BASH_REMATCH[2] >= 11) )); then
                printf '%s' "${candidate}"
                return 0
            fi
        fi
    done

    echo "ERROR: Python 3.11 or newer is required. Install 3.11+ and set CAPSTONE_PYTHON to its executable." >&2
    return 1
}

BASE_PYTHON="$(resolve_python)"

if [[ -x "${PYTHON_EXE}" ]]; then
    VENV_VERSION="$("${PYTHON_EXE}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    if [[ "${VENV_VERSION}" =~ ^([0-9]+)\.([0-9]+)$ ]] \
        && (( BASH_REMATCH[1] < 3 || (BASH_REMATCH[1] == 3 && BASH_REMATCH[2] < 11) )) \
        && [[ "${RECREATE_VENV}" != true ]]; then
        RECREATE_VENV=true
    elif [[ -z "${VENV_VERSION}" ]]; then
        RECREATE_VENV=true
    fi
fi

if [[ "${RECREATE_VENV}" == true ]]; then
    echo "Creating .venv with compatible Python: ${BASE_PYTHON}"
    rm -rf "${VENV_PATH}"
    "${BASE_PYTHON}" -m venv "${VENV_PATH}"
fi

if [[ ! -x "${PYTHON_EXE}" ]]; then
    echo "ERROR: Failed to create .venv or find its Python executable." >&2
    exit 1
fi

if [[ "${SKIP_INSTALL}" != true ]]; then
    echo "Installing/updating project dependencies..."
    "${PYTHON_EXE}" -m pip install --upgrade pip
    (
        cd "${REPO_ROOT}"
        "${PYTHON_EXE}" -m pip install -e ".[dev]"
    )
fi

export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
echo "Starting services..."
if (( ${#SERVICE_ARGS[@]} > 0 )); then
    exec "${PYTHON_EXE}" -m coding_agent.core.service_manager start "${SERVICE_ARGS[@]}"
else
    exec "${PYTHON_EXE}" -m coding_agent.core.service_manager start
fi
