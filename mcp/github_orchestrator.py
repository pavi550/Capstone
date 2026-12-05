import asyncio
import os
import sys

from config import GITHUB_VARIABLES, github_settings, settings
from langchain_core.messages import HumanMessage, ToolMessage
from launch import print_report, run
from llm_provider import get_llm_with_tools
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

READ_ONLY_TOOLS = {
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


async def run_github_pr_workflow(*, provider=None, model=None):
    values = settings()
    _, owner, repo, _ = github_settings(values)

    base_dir = os.path.dirname(os.path.abspath(__file__))
    server_script = os.path.join(base_dir, "github_mcp_server.py")
    child_env = {name: values[name] for name in GITHUB_VARIABLES if name in values}
    child_env["PYTHONUNBUFFERED"] = "1"
    child_env["PYTHONUTF8"] = "1"

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-u", server_script],
        env=child_env
    )

    err_file = await asyncio.to_thread(open, os.devnull, "w", encoding="utf-8")
    try:
        async with (
            stdio_client(server_params, errlog=err_file) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            await session.initialize()

            mcp_tools = await session.list_tools()
            llm_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema
                    }
                }
                for tool in mcp_tools.tools
                if tool.name in READ_ONLY_TOOLS
            ]
            if not llm_tools:
                raise RuntimeError("The GitHub MCP server exposes no read-only tools.")

            print(f"🔌 Connected to GitHub MCP Server! Learned {len(llm_tools)} tools.")
            llm_with_tools = get_llm_with_tools(
                llm_tools, provider=provider, model=model, values=values,
            )

            prompt = f"""
            You are a read-only GitHub repository analyst for {owner}/{repo}.
            Use only the available read-only tools to report repository metadata,
            branches, commits, and relevant files. Do not create branches, change
            files, commit, push, or create pull requests.
            """

            messages = [HumanMessage(content=prompt)]
            print(f"\nInspecting {owner}/{repo} in read-only mode...\n")

            while True:
                response = await llm_with_tools.ainvoke(messages)
                messages.append(response)

                if not response.tool_calls:
                    print("\nFinal GitHub Repository Report:")
                    print_report(response.content, values)
                    break

                for tool_call in response.tool_calls:
                    t_name = tool_call["name"]
                    if t_name not in READ_ONLY_TOOLS:
                        raise RuntimeError("Blocked non-read-only GitHub MCP tool call.")
                    print(f" Executing MCP Tool: {t_name}")
                    mcp_result = await session.call_tool(t_name, arguments=tool_call["args"])
                    result_text = "\n".join(
                        item.text for item in mcp_result.content if hasattr(item, "text")
                    )

                    messages.append(ToolMessage(
                        tool_call_id=tool_call["id"],
                        name=t_name,
                        content=result_text
                    ))

    finally:
        await asyncio.to_thread(err_file.close)


if __name__ == "__main__":
    sys.exit(run(run_github_pr_workflow))
