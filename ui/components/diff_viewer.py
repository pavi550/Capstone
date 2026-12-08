"""File-grouped, theme-aware, HTML-escaped Git Diff Viewer for the Control Centre."""

from __future__ import annotations

import html
from dataclasses import dataclass, field

import streamlit as st

from ui.components.status_cards import render_empty_state

_MAX_LINES_PER_FILE = 300


@dataclass
class _FileDiffBlock:
    file_path: str
    added: int = 0
    removed: int = 0
    lines: list[tuple[str, str]] = field(default_factory=list)


def count_diff_line_changes(unified_diff: str | None) -> tuple[int, int]:
    """Return (added_lines, removed_lines) from a unified git diff string."""
    if not unified_diff:
        return (0, 0)
    added = 0
    removed = 0
    for line in unified_diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return (added, removed)


def parse_diff_file_blocks(unified_diff: str) -> list[_FileDiffBlock]:
    """Group a unified diff into per-file blocks with +/- line counts."""
    if not unified_diff or not unified_diff.strip():
        return []
    blocks: list[_FileDiffBlock] = []
    current: _FileDiffBlock | None = None

    for raw_line in unified_diff.splitlines():
        if raw_line.startswith("diff --git "):
            parts = raw_line.split(" ")
            path_guess = parts[-1].removeprefix("b/") if len(parts) >= 4 else "unknown"
            current = _FileDiffBlock(file_path=path_guess)
            blocks.append(current)
            continue
        if raw_line.startswith("+++ b/"):
            fp = raw_line[6:].strip()
            if current is None:
                current = _FileDiffBlock(file_path=fp)
                blocks.append(current)
            else:
                current.file_path = fp
            continue
        if raw_line.startswith("--- a/"):
            if current is None:
                current = _FileDiffBlock(file_path=raw_line[6:].strip())
                blocks.append(current)
            continue
        if raw_line.startswith(("index ", "--- ", "+++ ", "new file mode", "deleted file mode")):
            continue

        if current is None:
            current = _FileDiffBlock(file_path="patch")
            blocks.append(current)

        if raw_line.startswith("@@ "):
            current.lines.append(("hunk", raw_line))
        elif raw_line.startswith("+"):
            current.added += 1
            current.lines.append(("add", raw_line))
        elif raw_line.startswith("-"):
            current.removed += 1
            current.lines.append(("del", raw_line))
        else:
            current.lines.append(("ctx", raw_line))

    return blocks


def _render_file_diff_html(block: _FileDiffBlock) -> str:
    rows: list[str] = []
    truncated = len(block.lines) > _MAX_LINES_PER_FILE
    visible_lines = block.lines[:_MAX_LINES_PER_FILE]
    for idx, (kind, text) in enumerate(visible_lines, start=1):
        cls = {
            "add": "sdlc-diff-line sdlc-diff-add",
            "del": "sdlc-diff-line sdlc-diff-del",
            "hunk": "sdlc-diff-line sdlc-diff-hunk",
        }.get(kind, "sdlc-diff-line")
        ln_txt = "" if kind == "hunk" else str(idx)
        rows.append(
            f'<div class="{cls}">'
            f'<span class="sdlc-diff-ln">{ln_txt}</span>'
            f"<span>{html.escape(text)}</span>"
            f"</div>"
        )
    if truncated:
        rem = len(block.lines) - _MAX_LINES_PER_FILE
        rows.append(
            '<div class="sdlc-diff-line sdlc-diff-hunk">'
            f'<span class="sdlc-diff-ln">…</span>'
            f"<span>{rem} additional diff line(s) truncated for UI responsiveness</span>"
            "</div>"
        )
    return f'<div class="sdlc-diff-box">{"".join(rows)}</div>'


def render_enhanced_git_diff_viewer(
    unified_diff: str | None,
    *,
    key_prefix: str = "diff",
    default_expand_first: bool = True,
) -> None:
    """Render an expandable, file-grouped Git diff viewer with green/red line highlights."""
    if not unified_diff or not unified_diff.strip():
        render_empty_state(
            "No Unified Git Diff Recorded Yet",
            "Run Code and Test Integration to inspect file-level code and test changes.",
            icon="○",
        )
        return

    blocks = parse_diff_file_blocks(unified_diff)
    total_add = sum(b.added for b in blocks)
    total_del = sum(b.removed for b in blocks)

    st.markdown(
        f'<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:6px;">'
        f"<span><strong>{len(blocks)}</strong> changed file(s)</span>"
        f'<span class="sdlc-diff-stats">'
        f'<span class="sdlc-stat-add">+{total_add}</span>'
        f'<span class="sdlc-stat-del">-{total_del}</span>'
        f"</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    if len(blocks) > 3:
        file_filter = (
            st.text_input(
                "Filter changed files",
                placeholder="Filter by filename or path...",
                key=f"{key_prefix}_file_filter",
            )
            .strip()
            .lower()
        )
        visible_blocks = [b for b in blocks if not file_filter or file_filter in b.file_path.lower()]
    else:
        visible_blocks = blocks

    for idx, block in enumerate(visible_blocks):
        label = f"{block.file_path}  (+{block.added} / -{block.removed})"
        with st.expander(label, expanded=(default_expand_first and idx == 0)):
            st.markdown(_render_file_diff_html(block), unsafe_allow_html=True)

    with st.expander("View raw unified patch", expanded=False):
        st.code(unified_diff[:25000], language="diff")
