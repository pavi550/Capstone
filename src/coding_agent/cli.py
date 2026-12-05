import argparse
import json
import sys
from pathlib import Path

from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import SDLCFrameworkError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.graph.sdlc_workflow import run_sdlc_workflow
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.workflow import WorkflowRunRequest
from coding_agent.stages.registry import get_default_registry


def _load_json_file(path_str: str) -> dict:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise TypeError("Stage input JSON must be an object.")
    return data


def _cmd_list_stages(args: argparse.Namespace) -> int:
    registry = get_default_registry()
    payload = [meta.model_dump(mode="json") for meta in registry.list_metadata()]
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_run_stage(args: argparse.Namespace) -> int:
    registry = get_default_registry()
    stage_id = StageId(args.stage)
    mode = ExecutionMode(args.mode)
    raw_input = _load_json_file(args.input)

    context = ExecutionContext(
        run_id=args.run_id or ExecutionContext().run_id,
        jira_issue_key=args.jira_key,
        artifact_root=args.artifact_root,
        execution_mode=mode,
    )
    stage = registry.get_stage(stage_id, mode=mode, variant=args.variant)
    result = stage.execute(raw_input, context)
    rendered = json.dumps(result.model_dump(mode="json"), indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8", newline="\n")
    else:
        print(rendered)
    return 0


def _cmd_run_workflow(args: argparse.Namespace) -> int:
    raw = _load_json_file(args.input)
    req_data = raw.get("requirement", raw)
    requirement = RequirementInput.model_validate(req_data)
    request = WorkflowRunRequest(
        requirement=requirement,
        jira_issue_key=args.jira_key,
        execution_mode=ExecutionMode(args.mode),
    )
    result = run_sdlc_workflow(request, artifact_root=args.artifact_root)
    rendered = json.dumps(result.model_dump(mode="json"), indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8", newline="\n")
    else:
        print(rendered)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m coding_agent.cli",
        description="Modular Agentic AI SDLC Framework CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_p = sub.add_parser("list-stages", help="List registered SDLC stages and variants.")
    list_p.set_defaults(func=_cmd_list_stages)

    run_p = sub.add_parser("run-stage", help="Execute a single SDLC stage independently.")
    run_p.add_argument("--stage", required=True, choices=[s.value for s in StageId])
    run_p.add_argument("--input", required=True, help="Path to JSON input fixture or artifact.")
    run_p.add_argument("--mode", default="mock", choices=[m.value for m in ExecutionMode])
    run_p.add_argument("--variant", default="default", help="Registered stage variant.")
    run_p.add_argument("--run-id", default=None, help="Optional explicit run ID.")
    run_p.add_argument("--jira-key", default=None, help="Optional Jira issue key (e.g. CP-3).")
    run_p.add_argument("--artifact-root", default="artifacts", help="Artifact root directory.")
    run_p.add_argument("--output", default=None, help="Optional file path to write JSON output.")
    run_p.set_defaults(func=_cmd_run_stage)

    wf_p = sub.add_parser("run-workflow", help="Execute the end-to-end SDLC LangGraph skeleton.")
    wf_p.add_argument("--input", required=True, help="Path to requirement JSON fixture.")
    wf_p.add_argument("--mode", default="mock", choices=[m.value for m in ExecutionMode])
    wf_p.add_argument("--jira-key", default=None, help="Optional Jira issue key (e.g. CP-3).")
    wf_p.add_argument("--artifact-root", default="artifacts", help="Artifact root directory.")
    wf_p.add_argument("--output", default=None, help="Optional file path to write JSON output.")
    wf_p.set_defaults(func=_cmd_run_workflow)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (SDLCFrameworkError, FileNotFoundError, TypeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
