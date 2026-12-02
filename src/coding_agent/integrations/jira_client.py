import re
from typing import Any
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel
from requests.auth import HTTPBasicAuth

from coding_agent.config import settings
from coding_agent.schemas.planning import RequirementInput

ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
AC_HEADING_PATTERN = re.compile(
    r"^\s*(?:#+\s*)?acceptance\s+criteria\s*:?\s*$",
    re.IGNORECASE,
)
BULLET_PATTERN = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$")
SECTION_HEADING_PATTERN = re.compile(
    r"^\s*(?:#+\s+.*|[A-Za-z][A-Za-z0-9 /_-]{1,40}:\s*)$"
)


class JiraClientError(RuntimeError):
    """Base error for Jira integration failures."""


class JiraConfigurationError(JiraClientError):
    """Raised when Jira credentials or URL settings are missing or invalid."""


class JiraNotFoundError(JiraClientError):
    """Raised when a requested Jira issue cannot be found."""


class JiraIssueSummary(BaseModel):
    key: str
    summary: str
    status: str = "Unknown"
    issue_type: str = "Task"


def validate_issue_key(issue_key: str) -> str:
    clean = issue_key.strip().upper()
    if not ISSUE_KEY_PATTERN.fullmatch(clean):
        raise ValueError("Invalid Jira issue key. Expected format like 'CP-2'.")
    return clean


def _validate_base_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise JiraConfigurationError("JIRA_BASE_URL must be a valid HTTPS URL.")
    return url


def _jira_connection() -> tuple[str, HTTPBasicAuth, dict[str, str]]:
    missing = [
        name
        for name, val in (
            ("JIRA_BASE_URL", settings.jira_base_url),
            ("JIRA_EMAIL", settings.jira_email),
            ("JIRA_API_TOKEN", settings.jira_api_token),
        )
        if not val.strip()
    ]
    if missing:
        raise JiraConfigurationError(
            "Missing Jira configuration: " + ", ".join(missing)
        )
    base_url = _validate_base_url(settings.jira_base_url)
    auth = HTTPBasicAuth(settings.jira_email.strip(), settings.jira_api_token.strip())
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    return base_url, auth, headers


def _check_response(response: requests.Response, action: str) -> None:
    if response.status_code in (401, 403):
        raise JiraClientError(
            f"Jira authentication failed (HTTP {response.status_code}) while {action}. "
            "Verify JIRA_EMAIL, JIRA_API_TOKEN, and project permissions."
        )
    if response.status_code == 404:
        raise JiraNotFoundError(f"Jira resource not found (404) while {action}.")
    if response.status_code != 200:
        raise JiraClientError(
            f"Jira API error (HTTP {response.status_code}) while {action}."
        )


def adf_to_text(node: Any) -> str:
    """Convert Atlassian Document Format (ADF) JSON or plain text into readable text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if not isinstance(node, dict):
        return str(node).strip()

    node_type = node.get("type", "")
    if node_type == "text":
        return str(node.get("text", ""))
    if node_type == "hardBreak":
        return "\n"
    if node_type == "inlineCard":
        url = node.get("attrs", {}).get("url", "")
        return str(url)

    children = node.get("content", [])
    if not isinstance(children, list):
        return ""

    if node_type == "bulletList":
        lines = []
        for item in children:
            text = adf_to_text(item).strip()
            if text:
                lines.append(f"- {text}")
        return "\n".join(lines)

    if node_type == "orderedList":
        lines = []
        for idx, item in enumerate(children, start=1):
            text = adf_to_text(item).strip()
            if text:
                lines.append(f"{idx}. {text}")
        return "\n".join(lines)

    if node_type in {"paragraph", "heading", "listItem", "blockquote", "codeBlock"}:
        parts = [adf_to_text(child) for child in children]
        return "".join(parts).strip()

    blocks = [adf_to_text(child).strip() for child in children]
    return "\n\n".join(block for block in blocks if block)


def extract_acceptance_criteria(description: str) -> list[str]:
    """Extract bullet or numbered acceptance criteria items from a description."""
    if not description.strip():
        return []

    lines = description.splitlines()
    criteria: list[str] = []
    in_section = False

    for line in lines:
        stripped = line.strip()
        if not in_section:
            if AC_HEADING_PATTERN.match(stripped):
                in_section = True
            continue

        if not stripped:
            continue

        if SECTION_HEADING_PATTERN.match(stripped):
            if criteria:
                break
            continue

        bullet_match = BULLET_PATTERN.match(stripped)
        if bullet_match:
            criteria.append(bullet_match.group(1).strip())
            continue

        criteria.append(stripped)

    return criteria


def list_open_issues(
    jql: str | None = None,
    max_results: int = 50,
) -> list[JiraIssueSummary]:
    """List open Jira tickets using Jira REST API v3 JQL search."""
    base_url, auth, headers = _jira_connection()
    query = (jql or 'project = "CP" AND status != Done ORDER BY created DESC').strip()

    try:
        response = requests.get(
            f"{base_url}/rest/api/3/search/jql",
            headers=headers,
            auth=auth,
            params={
                "jql": query,
                "fields": "summary,status,issuetype",
                "maxResults": max_results,
            },
            allow_redirects=False,
            timeout=15,
        )
    except requests.RequestException as exc:
        raise JiraClientError(f"Failed to connect to Jira: {exc}") from exc

    _check_response(response, "listing open Jira issues")
    issues = response.json().get("issues", [])
    results: list[JiraIssueSummary] = []
    for issue in issues:
        fields = issue.get("fields", {})
        results.append(
            JiraIssueSummary(
                key=str(issue.get("key", "")),
                summary=str(fields.get("summary") or "No summary"),
                status=str(fields.get("status", {}).get("name") or "Unknown"),
                issue_type=str(fields.get("issuetype", {}).get("name") or "Task"),
            )
        )
    return results


def fetch_issue_as_requirement(issue_key: str) -> RequirementInput:
    """Fetch a Jira issue by key and map it to a RequirementInput."""
    clean_key = validate_issue_key(issue_key)
    base_url, auth, headers = _jira_connection()

    try:
        response = requests.get(
            f"{base_url}/rest/api/3/issue/{clean_key}",
            headers=headers,
            auth=auth,
            params={"fields": "summary,description,status,issuetype,updated"},
            allow_redirects=False,
            timeout=15,
        )
    except requests.RequestException as exc:
        raise JiraClientError(
            f"Failed to connect to Jira while fetching {clean_key}: {exc}"
        ) from exc

    _check_response(response, f"fetching Jira issue {clean_key}")
    data = response.json()
    fields = data.get("fields")
    if not isinstance(fields, dict):
        raise JiraClientError(f"Jira returned invalid fields for {clean_key}.")

    summary = str(fields.get("summary") or clean_key).strip()
    description_text = adf_to_text(fields.get("description")).strip()
    if not description_text:
        description_text = summary

    criteria = extract_acceptance_criteria(description_text)

    return RequirementInput(
        title=f"{clean_key}: {summary}",
        description=description_text,
        acceptance_criteria=criteria,
    )
