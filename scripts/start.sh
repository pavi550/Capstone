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

if [[ -n "${CAPSTONE_PYTHON:-}" || ! -x "${PYTHON_EXE}" ]]; then
    RECREATE_VENV=true
fi

if [[ -f "${VENV_PATH}/pyvenv.cfg" ]]; then
    RECORDED_PYTHON="$(sed -n 's/^executable *= *//p' "${VENV_PATH}/pyvenv.cfg" | head -n 1)"
    if [[ -n "${RECORDED_PYTHON}" && ! -e "${RECORDED_PYTHON}" ]]; then
        RECREATE_VENV=true
    fi
fi

if [[ "${RECREATE_VENV}" == true ]]; then
    echo "Creating .venv..."
    rm -rf "${VENV_PATH}"

    if [[ -n "${CAPSTONE_PYTHON:-}" ]]; then
        "${CAPSTONE_PYTHON}" -m venv "${VENV_PATH}"
    elif command -v python3.11 >/dev/null 2>&1; then
        python3.11 -m venv "${VENV_PATH}"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -m venv "${VENV_PATH}"
    else
        python -m venv "${VENV_PATH}"
    fi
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
exec "${PYTHON_EXE}" -m coding_agent.core.service_manager start "${SERVICE_ARGS[@]}"
