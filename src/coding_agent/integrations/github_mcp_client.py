import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from coding_agent.config import REPO_ROOT

READ_ONLY_TOOLS = frozenset(
    {
        "compare_commits",
        "get_branch",
        "get_commit",
        "get_repository",
        "get_repository_tree",
        "list_branches",
        "list_commits",
        "list_issues",
        "list_pull_requests",
        "list_repo_files",
        "read_file",
        "search_repo_code",
    }
)

_TYPE_CHECKS = {
    "array": list,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "object": dict,
    "string": str,
}


class GitHubMCPError(RuntimeError):
    """Sanitized GitHub MCP integration failure."""


def _environment_values() -> dict[str, str]:
    env_file = os.environ.get("CAPSTONE_ENV_FILE")
    path = Path(env_file).expanduser() if env_file else REPO_ROOT / ".env"
    try:
        local = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
    except (OSError, UnicodeError):
        raise GitHubMCPError("Could not read the configured environment file.") from None
    return {
        **{key: value or "" for key, value in local.items()},
        **os.environ,
    }


def _validate_arguments(schema: dict, arguments: dict) -> None:
    if not isinstance(arguments, dict):
        raise GitHubMCPError("GitHub MCP tool arguments must be an object.")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise GitHubMCPError("GitHub MCP tool advertised an invalid argument schema.")
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise GitHubMCPError("GitHub MCP tool advertised an invalid argument schema.")
    if set(arguments) - set(properties):
        raise GitHubMCPError("GitHub MCP tool arguments contain unsupported fields.")
    missing = set(required) - set(arguments)
    if missing:
        raise GitHubMCPError("GitHub MCP tool arguments are missing required fields.")
    for name, value in arguments.items():
        property_schema = properties[name]
        if not isinstance(property_schema, dict):
            raise GitHubMCPError("GitHub MCP tool advertised an invalid argument schema.")
        expected = property_schema.get("type")
        expected_type = _TYPE_CHECKS.get(expected)
        if expected_type and (
            not isinstance(value, expected_type)
            or expected == "integer" and isinstance(value, bool)
            or expected == "number" and isinstance(value, bool)
        ):
            raise GitHubMCPError(f"GitHub MCP argument '{name}' has an invalid type.")
        if "enum" in property_schema and value not in property_schema["enum"]:
            raise GitHubMCPError(f"GitHub MCP argument '{name}' is not an allowed value.")


class GitHubMCPClient:
    """MCP stdio client that exposes only discovered read-only GitHub tools."""

    def __init__(
        self,
        owner: str,
        repository: str,
        *,
        branch: str = "main",
        timeout: float = 30,
        token: str | None = None,
        server_script: str | Path | None = None,
    ):
        if not owner or not repository or not branch:
            raise GitHubMCPError("A validated GitHub owner, repository, and branch are required.")
        if not 1 <= timeout <= 120:
            raise GitHubMCPError("GitHub MCP timeout must be between 1 and 120 seconds.")
        self.owner = owner
        self.repository = repository
        self.branch = branch
        self.timeout = timeout
        values = _environment_values()
        self._token = token if token is not None else values.get("GITHUB_TOKEN", "").strip()
        if not self._token:
            raise GitHubMCPError("Missing required configuration: GITHUB_TOKEN.")
        self._server_script = Path(server_script) if server_script else (
            REPO_ROOT / "mcp" / "github_mcp_server.py"
        )
        self._exit_stack: AsyncExitStack | None = None
        self._session = None
        self._tools: dict[str, dict] = {}
        self.metrics: dict[str, float] = {}

    async def __aenter__(self):
        if not self._server_script.is_file():
            raise GitHubMCPError("The configured GitHub MCP server file is missing.")
        try:
            from mcp.client.session import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ImportError:
            raise GitHubMCPError(
                "The MCP SDK is unavailable; install the MCP integration dependencies."
            ) from None
        child_env = {
            "GITHUB_TOKEN": self._token,
            "GITHUB_OWNER": self.owner,
            "GITHUB_REPO": self.repository,
            "GITHUB_BRANCH": self.branch,
            "GITHUB_MCP_TIMEOUT_SECONDS": str(self.timeout),
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
        }
        try:
            self._exit_stack = AsyncExitStack()
            await self._exit_stack.__aenter__()
            stderr = await asyncio.to_thread(
                open, os.devnull, "w", encoding="utf-8"
            )
            self._exit_stack.callback(stderr.close)
            server_params = StdioServerParameters(
                command=sys.executable,
                args=["-u", str(self._server_script)],
                env=child_env,
            )
            read_stream, write_stream = await asyncio.wait_for(
                self._exit_stack.enter_async_context(
                    stdio_client(server_params, errlog=stderr)
                ),
                timeout=self.timeout,
            )
            self._session = ClientSession(read_stream, write_stream)
            await self._exit_stack.enter_async_context(self._session)
            await asyncio.wait_for(self._session.initialize(), timeout=self.timeout)
            discovery_started = time.perf_counter()
            listed = await asyncio.wait_for(self._session.list_tools(), timeout=self.timeout)
            self.metrics["tool_discovery_seconds"] = round(
                time.perf_counter() - discovery_started, 6
            )
            listed_tools = getattr(listed, "tools", None)
            if not isinstance(listed_tools, list):
                raise GitHubMCPError("GitHub MCP server returned an invalid tool list.")
            for tool in listed_tools:
                if tool.name not in READ_ONLY_TOOLS:
                    continue
                schema = getattr(tool, "input_schema", None)
                if not isinstance(schema, dict):
                    raise GitHubMCPError(
                        f"GitHub MCP tool '{tool.name}' advertised an invalid argument schema."
                    )
                self._tools[tool.name] = {
                    "schema": schema,
                    "description": tool.description,
                }
            if not self._tools:
                raise GitHubMCPError("The GitHub MCP server exposes no supported read-only tools.")
            return self
        except GitHubMCPError:
            await self._close()
            raise
        except TimeoutError:
            self.metrics["connection_timeout"] = 1.0
            await self._close()
            raise GitHubMCPError("Timed out while connecting to the GitHub MCP server.") from None
        except Exception:  # noqa: BLE001 - MCP SDK startup errors vary by transport version
            await self._close()
            raise GitHubMCPError(
                "Could not connect to the GitHub MCP server; verify its dependencies and configuration."
            ) from None

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self._close(exc_type, exc_value, traceback)

    async def _close(self, exc_type=None, exc_value=None, traceback=None):
        self._session = None
        if self._exit_stack is not None:
            await self._exit_stack.__aexit__(exc_type, exc_value, traceback)
            self._exit_stack = None

    @property
    def available_tools(self) -> list[str]:
        return sorted(self._tools)

    async def call_read_only_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if name not in READ_ONLY_TOOLS:
            raise GitHubMCPError("Blocked non-read-only GitHub MCP tool.")
        if self._session is None:
            raise GitHubMCPError("GitHub MCP client is not connected.")
        tool = self._tools.get(name)
        if tool is None:
            raise GitHubMCPError(f"GitHub MCP tool '{name}' is unavailable.")
        arguments = arguments or {}
        _validate_arguments(tool["schema"], arguments)
        started = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                self._session.call_tool(name, arguments=arguments),
                timeout=self.timeout,
            )
        except TimeoutError:
            self.metrics[f"{name}_seconds"] = round(time.perf_counter() - started, 6)
            raise GitHubMCPError("GitHub MCP request timed out.") from None
        except Exception:  # noqa: BLE001 - MCP SDK call errors vary by transport version
            self.metrics[f"{name}_seconds"] = round(time.perf_counter() - started, 6)
            raise GitHubMCPError("GitHub MCP request failed.") from None
        self.metrics[f"{name}_seconds"] = round(time.perf_counter() - started, 6)
        is_error = getattr(result, "isError", None)
        if (
            is_error not in (True, False, None)
            or not isinstance(getattr(result, "content", None), list)
        ):
            raise GitHubMCPError("GitHub MCP tool returned an invalid response.")
        text = "\n".join(
            item.text for item in result.content if isinstance(getattr(item, "text", None), str)
        )
        text = text.replace(self._token, "[REDACTED]") if self._token else text
        if is_error is True:
            lowered = text.casefold()
            if "timed out" in lowered or "timeout" in lowered:
                raise GitHubMCPError("GitHub request timed out.")
            if "rate limit" in lowered:
                raise GitHubMCPError("GitHub API rate limit reached.")
            if "authentication" in lowered:
                raise GitHubMCPError("GitHub authentication failed.")
            if "not found" in lowered:
                raise GitHubMCPError("GitHub resource was not found or is inaccessible.")
            if "permission" in lowered:
                raise GitHubMCPError("GitHub token does not have read permission.")
            raise GitHubMCPError("GitHub MCP tool returned an error.")
        if not text:
            raise GitHubMCPError("GitHub MCP tool returned an empty response.")
        def redact(value):
            if isinstance(value, str):
                return value.replace(self._token, "[REDACTED]") if self._token else value
            if isinstance(value, list):
                return [redact(item) for item in value]
            if isinstance(value, dict):
                return {key: redact(item) for key, item in value.items()}
            return value

        try:
            return redact(json.loads(text))
        except json.JSONDecodeError:
            return text
