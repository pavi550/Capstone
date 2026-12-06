"""Pure-Python Apache ECharts option builders and data helpers for the Quality stage.

Zero Streamlit or pandas imports so every chart specification and metric derivation can be
unit-tested directly and rendered safely in Windows WDAC environments.

Strictly separates **Measured Execution Evidence** from **Illustrative Demo Data (Spring PetClinic · CP-3)**
so synthetic demonstration metrics are never presented as real measurements.
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# Illustrative Demo Dataset (Spring PetClinic · CP-3 — explicitly labeled)
# ---------------------------------------------------------------------------

ILLUSTRATIVE_KPIS: list[dict[str, Any]] = [
    {"label": "Overall quality", "value": "92/100", "delta": "+12 points"},
    {"label": "Test pass rate", "value": "100%", "delta": "All tests passed"},
    {"label": "Code coverage", "value": "86%", "delta": "+8 percentage points"},
    {"label": "Critical defects", "value": "0", "delta": "No open critical defects"},
    {"label": "Review precision", "value": "91%", "delta": "+16 percentage points"},
    {"label": "Human effort saved", "value": "42%", "delta": "Compared with manual"},
]

RADAR_DIMENSIONS: tuple[str, ...] = (
    "Functional Completeness",
    "Testing",
    "Code Quality",
    "Security",
    "Maintainability",
    "Code Review",
)

ILLUSTRATIVE_RADAR_SCORES: dict[str, list[int]] = {
    "Manual SDLC": [82, 76, 78, 80, 79, 75],
    "Basic AI": [86, 80, 81, 79, 82, 78],
    "Proposed AI SDLC": [95, 94, 91, 93, 91, 92],
}

ILLUSTRATIVE_BENCHMARK_CATEGORIES: tuple[str, ...] = (
    "Coverage",
    "Precision",
    "Recall",
    "F1-score",
    "Acceptance",
)

ILLUSTRATIVE_BENCHMARK_SERIES: dict[str, list[int]] = {
    "Manual": [78, 75, 79, 77, 82],
    "Basic AI": [80, 79, 82, 80, 85],
    "Proposed AI": [86, 91, 92, 91, 94],
}

ILLUSTRATIVE_BULLET_THRESHOLDS: list[dict[str, Any]] = [
    {"metric": "Code coverage", "actual": 86, "target": 80, "unit": "%"},
    {"metric": "Test pass rate", "actual": 100, "target": 100, "unit": "%"},
    {"metric": "Maintainability score", "actual": 91, "target": 85, "unit": "%"},
    {"metric": "Review precision", "actual": 91, "target": 85, "unit": "%"},
    {"metric": "Review recall", "actual": 92, "target": 90, "unit": "%"},
    {"metric": "First-pass acceptance", "actual": 94, "target": 90, "unit": "%"},
]

ILLUSTRATIVE_DEFECT_FINDINGS: list[dict[str, Any]] = [
    # 0 Critical, 4 High, 8 Medium, 12 Low = 24 consolidated findings
    {"severity": "High", "file": "OwnerController.java", "line": 104, "tool": "REAV Ensemble", "evidence": "Missing upper bound check on page size parameter.", "status": "Open"},
    {"severity": "High", "file": "OwnerRepository.java", "line": 42, "tool": "SpotBugs / REAV", "evidence": "Unbounded pageable query could scan full owners table.", "status": "Resolved"},
    {"severity": "High", "file": "OwnerController.java", "line": 118, "tool": "SAST / Security", "evidence": "Unvalidated negative page index passed to PageRequest.", "status": "Resolved"},
    {"severity": "High", "file": "ownersList.html", "line": 51, "tool": "REAV Ensemble", "evidence": "Pagination link omits query filter parameter during page switch.", "status": "Open"},
    {"severity": "Medium", "file": "OwnerController.java", "line": 96, "tool": "PMD", "evidence": "Pagination page size constant duplicated across handler methods.", "status": "Resolved"},
    {"severity": "Medium", "file": "OwnerControllerTests.java", "line": 134, "tool": "REAV Ensemble", "evidence": "Missing boundary test for page number exceeding total pages.", "status": "Open"},
    {"severity": "Medium", "file": "OwnerController.java", "line": 127, "tool": "SonarQube", "evidence": "Cognitive complexity of processFindForm slightly above guideline.", "status": "Open"},
    {"severity": "Medium", "file": "ownersList.html", "line": 63, "tool": "Checkstyle / A11y", "evidence": "Pagination nav element missing aria-label attribute.", "status": "Resolved"},
    {"severity": "Medium", "file": "OwnerRepository.java", "line": 39, "tool": "REAV Ensemble", "evidence": "Sort order not explicitly deterministic for identical last names.", "status": "Open"},
    {"severity": "Medium", "file": "OwnerControllerTests.java", "line": 148, "tool": "REAV Ensemble", "evidence": "Assertion checks list size but not totalPages model attribute.", "status": "Resolved"},
    {"severity": "Medium", "file": "messages.properties", "line": 22, "tool": "I18n Check", "evidence": "Pagination label key added to base bundle; verify localized bundles.", "status": "Open"},
    {"severity": "Medium", "file": "OwnerController.java", "line": 111, "tool": "PMD", "evidence": "Model attribute key literals should use shared constants.", "status": "Resolved"},
    *[
        {
            "severity": "Low",
            "file": f"OwnerModulePart{(i % 3) + 1}.java",
            "line": 20 + i * 7,
            "tool": "Checkstyle" if i % 2 == 0 else "SonarQube",
            "evidence": f"Minor style/readability suggestion #{i + 1} (formatting or Javadoc polish).",
            "status": "Resolved" if i < 8 else "Open",
        }
        for i in range(12)
    ],
]

REAV_HEATMAP_REVIEWERS: tuple[str, ...] = ("GPT", "Claude", "Gemini", "REAV")
REAV_HEATMAP_DIMENSIONS: tuple[str, ...] = (
    "Functionality",
    "Security",
    "Performance",
    "Maintainability",
    "Architecture",
    "Test completeness",
)
# Exact illustrative F1-scores (not measured model performance)
ILLUSTRATIVE_REAV_HEATMAP: list[list[int]] = [
    [92, 87, 84, 96],  # Functionality
    [86, 94, 81, 95],  # Security
    [84, 85, 93, 94],  # Performance
    [88, 92, 86, 96],  # Maintainability
    [91, 89, 85, 95],  # Architecture
    [87, 85, 92, 97],  # Test completeness
]

ITERATION_STAGES: tuple[str, ...] = ("Initial", "Review 1", "Rework 1", "Review 2", "Final")
ILLUSTRATIVE_ITERATION_TRENDS: dict[str, list[int]] = {
    "Manual SDLC": [58, 66, 72, 77, 80],
    "Basic AI SDLC": [64, 70, 75, 80, 83],
    "Proposed AI SDLC": [74, 82, 88, 91, 94],
}

EFFORT_ACTIVITIES: tuple[str, ...] = (
    "Requirement",
    "Planning",
    "Implementation",
    "Testing",
    "Review",
    "Rework",
)
ILLUSTRATIVE_EFFORT_HOURS: dict[str, list[float]] = {
    "Manual SDLC": [2.0, 3.0, 10.0, 4.0, 5.0, 4.0],         # 28.0 hrs
    "Basic AI SDLC": [2.0, 2.0, 5.0, 3.0, 5.0, 3.0],        # 20.0 hrs
    "Proposed AI SDLC": [1.5, 1.5, 4.0, 2.5, 2.0, 2.0],     # 13.5 hrs (51.8% reduction vs 28.0)
}

ILLUSTRATIVE_WATERFALL_STEPS: list[dict[str, Any]] = [
    {"label": "Raw findings", "value": 44, "kind": "total"},
    {"label": "Deduplicated", "value": -20, "kind": "reduction"},
    {"label": "Unique findings", "value": 24, "kind": "subtotal"},
    {"label": "Refuted", "value": -7, "kind": "reduction"},
    {"label": "Uncertain (open)", "value": -3, "kind": "uncertain"},
    {"label": "Confirmed findings", "value": 14, "kind": "total"},
]


# ---------------------------------------------------------------------------
# Live Measured Data Extractors (Zero Fabrication)
# ---------------------------------------------------------------------------


def extract_live_kpis(run: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Derive the 6 top KPI cards strictly from measured execution evidence."""
    run = run or {}
    test_ev = run.get("testing_evidence") or {}
    val_ev = run.get("validation_evidence") or {}
    latest_review = run.get("latest_review") or {}
    metrics = run.get("metrics") or {}

    final_score = metrics.get("final_score")
    first_pass = metrics.get("first_pass_score")
    score_delta = None
    if final_score is not None and first_pass is not None:
        diff = round(float(final_score) - float(first_pass), 1)
        score_delta = f"{diff:+.1f} vs first-pass" if diff != 0 else "First-pass matched"

    total_t = int(test_ev.get("total_tests") or 0)
    passed_t = int(test_ev.get("passed_tests") or 0)
    failed_t = int(test_ev.get("failed_tests") or 0)
    if total_t > 0 and test_ev.get("evidence_verified"):
        pass_rate_val = f"{(passed_t / total_t) * 100.0:.0f}%"
        pass_rate_delta = "All tests passed" if failed_t == 0 else f"{failed_t} failed"
    else:
        pass_rate_val = "Unavailable"
        pass_rate_delta = "No verified test evidence"

    line_cov = test_ev.get("line_coverage_percent")
    cov_val = f"{float(line_cov):.0f}%" if line_cov is not None else "Unavailable"

    live_findings = extract_live_defect_findings(run)
    crit_cnt = sum(1 for f in live_findings if str(f.get("severity", "")).lower() == "critical")
    has_finding_sources = bool(val_ev or latest_review)

    return [
        {
            "label": "Overall quality",
            "value": f"{float(final_score):.0f}/100" if final_score is not None else "Unavailable",
            "delta": score_delta or "Pending scoring",
        },
        {
            "label": "Test pass rate",
            "value": pass_rate_val,
            "delta": pass_rate_delta,
        },
        {
            "label": "Code coverage",
            "value": cov_val,
            "delta": "Measured via coverage XML" if line_cov is not None else "Coverage report unavailable",
        },
        {
            "label": "Critical defects",
            "value": str(crit_cnt) if has_finding_sources else "Unavailable",
            "delta": (
                "No open critical defects"
                if (has_finding_sources and crit_cnt == 0)
                else (f"{crit_cnt} critical finding(s)" if has_finding_sources else "No review/security scan yet")
            ),
        },
        {
            "label": "Review precision",
            "value": "Unavailable",
            "delta": "Requires labeled reference dataset",
        },
        {
            "label": "Human effort saved",
            "value": "Unavailable",
            "delta": "Requires manual SDLC baseline",
        },
    ]


def extract_live_defect_findings(run: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Normalize real validation security/secret/static findings and Review Agent findings."""
    run = run or {}
    val_ev = run.get("validation_evidence") or {}
    latest_review = run.get("latest_review") or {}
    out: list[dict[str, Any]] = []

    for item in val_ev.get("secret_findings") or []:
        if isinstance(item, dict):
            out.append(
                {
                    "severity": "Critical",
                    "file": str(item.get("file_path") or "diff"),
                    "line": item.get("line_number") or "-",
                    "tool": "Secret Scanner",
                    "evidence": str(item.get("message") or item.get("pattern") or "Potential secret detected"),
                    "status": "Open",
                }
            )
    for item in val_ev.get("security_findings") or []:
        if isinstance(item, dict):
            out.append(
                {
                    "severity": str(item.get("severity") or "High").title(),
                    "file": str(item.get("file_path") or "diff"),
                    "line": item.get("line_number") or "-",
                    "tool": f"Guardrail ({item.get('rule_id') or 'SAST'})",
                    "evidence": str(item.get("message") or "Security guardrail finding"),
                    "status": "Open",
                }
            )
    for item in val_ev.get("static_findings") or []:
        if isinstance(item, dict):
            out.append(
                {
                    "severity": str(item.get("severity") or "Low").title(),
                    "file": str(item.get("file_path") or "diff"),
                    "line": item.get("line_number") or "-",
                    "tool": f"Static ({item.get('rule_id') or 'Style'})",
                    "evidence": str(item.get("message") or "Static finding"),
                    "status": "Open",
                }
            )
    for item in latest_review.get("findings") or []:
        if isinstance(item, dict):
            out.append(
                {
                    "severity": str(item.get("severity") or "Medium").title(),
                    "file": str(item.get("file_path") or "-"),
                    "line": item.get("line_number") or "-",
                    "tool": "AI Review Agent",
                    "evidence": str(item.get("description") or ""),
                    "status": "Confirmed" if item.get("confirmed") else "Uncertain",
                }
            )
    return out


def extract_live_bullet_thresholds(run: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return measurable bullet threshold entries from real execution evidence."""
    run = run or {}
    test_ev = run.get("testing_evidence") or {}
    metrics = run.get("metrics") or {}
    items: list[dict[str, Any]] = []

    total_t = int(test_ev.get("total_tests") or 0)
    passed_t = int(test_ev.get("passed_tests") or 0)
    if total_t > 0 and test_ev.get("evidence_verified"):
        items.append(
            {
                "metric": "Test pass rate",
                "actual": round((passed_t / total_t) * 100.0, 1),
                "target": 100,
                "unit": "%",
            }
        )
    if test_ev.get("line_coverage_percent") is not None:
        items.append(
            {
                "metric": "Code coverage",
                "actual": round(float(test_ev["line_coverage_percent"]), 1),
                "target": 80,
                "unit": "%",
            }
        )
    if metrics.get("final_score") is not None:
        items.append(
            {
                "metric": "Overall quality score",
                "actual": round(float(metrics["final_score"]), 1),
                "target": 80,
                "unit": "%",
            }
        )
    return items


# ---------------------------------------------------------------------------
# Apache ECharts 6.1 Option Builders (JSON-only, light/dark theme safe)
# ---------------------------------------------------------------------------


def build_radar_chart_option(
    series_map: dict[str, list[float | int]],
    selected_series: list[str] | None = None,
) -> dict[str, Any]:
    """2. Radar chart — Overall software quality across 6 normalized dimensions."""
    palette = {
        "Manual SDLC": "#64748B",
        "Basic AI": "#D97706",
        "Proposed AI SDLC": "#2563EB",
    }
    chosen = [name for name in (selected_series or list(series_map.keys())) if name in series_map]
    data_items = [
        {
            "value": series_map[name],
            "name": name,
            "lineStyle": {"width": 2.5 if name == "Proposed AI SDLC" else 2, "color": palette.get(name, "#2563EB")},
            "itemStyle": {"color": palette.get(name, "#2563EB")},
            "areaStyle": {"opacity": 0.18 if name == "Proposed AI SDLC" else 0.08},
        }
        for name in chosen
    ]
    return {
        "tooltip": {"trigger": "item"},
        "legend": {"bottom": 0, "data": chosen},
        "radar": {
            "indicator": [{"name": dim, "max": 100} for dim in RADAR_DIMENSIONS],
            "radius": "64%",
            "splitNumber": 4,
        },
        "series": [{"type": "radar", "data": data_items}],
    }


def build_grouped_benchmark_bar_option(
    categories: tuple[str, ...] = ILLUSTRATIVE_BENCHMARK_CATEGORIES,
    series_map: dict[str, list[float | int]] = ILLUSTRATIVE_BENCHMARK_SERIES,
) -> dict[str, Any]:
    """3. Grouped bar chart — Software engineering benchmark comparison (0–100%)."""
    colors = {"Manual": "#64748B", "Basic AI": "#D97706", "Proposed AI": "#2563EB"}
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 0},
        "grid": {"left": 48, "right": 20, "top": 40, "bottom": 36},
        "xAxis": {"type": "category", "data": list(categories)},
        "yAxis": {"type": "value", "min": 0, "max": 100, "axisLabel": {"formatter": "{value}%"}},
        "series": [
            {
                "name": name,
                "type": "bar",
                "barGap": "12%",
                "itemStyle": {"color": colors.get(name, "#2563EB")},
                "label": {"show": True, "position": "top", "formatter": "{c}%", "fontSize": 11},
                "data": values,
            }
            for name, values in series_map.items()
        ],
    }


def build_bullet_threshold_option(items: list[dict[str, Any]]) -> dict[str, Any]:
    """4. Compact bullet charts — Actual quality metrics vs. target vertical markers."""
    labels = [item["metric"] for item in reversed(items)]
    actuals = [
        {
            "value": item["actual"],
            "itemStyle": {
                "color": "#16A34A" if item["actual"] >= item["target"] else "#DC2626",
            },
        }
        for item in reversed(items)
    ]
    targets = [
        {"name": item["metric"], "value": [item["target"], idx]}
        for idx, item in enumerate(reversed(items))
    ]
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 0, "data": ["Actual", "Target threshold"]},
        "grid": {"left": 150, "right": 48, "top": 36, "bottom": 28},
        "xAxis": {"type": "value", "min": 0, "max": 100, "axisLabel": {"formatter": "{value}%"}},
        "yAxis": {"type": "category", "data": labels},
        "series": [
            {
                "name": "Actual",
                "type": "bar",
                "barWidth": 16,
                "showBackground": True,
                "backgroundStyle": {"color": "rgba(148, 163, 184, 0.22)"},
                "label": {"show": True, "position": "right", "formatter": "{c}%"},
                "data": actuals,
            },
            {
                "name": "Target threshold",
                "type": "scatter",
                "symbol": "rect",
                "symbolSize": [4, 24],
                "itemStyle": {"color": "#0F172A"},
                "z": 10,
                "data": targets,
            },
        ],
    }


def build_defect_donut_option(findings: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, int]]:
    """5. Donut chart — Defect severity distribution across Critical / High / Medium / Low."""
    counts = {"Critical": 0, "High": 0, "Medium": 0, "Low": 0}
    for f in findings:
        sev = str(f.get("severity") or "Low").title()
        if sev in counts:
            counts[sev] += 1
        else:
            counts["Low"] += 1

    colors = {
        "Critical": "#DC2626",
        "High": "#EA580C",
        "Medium": "#D97706",
        "Low": "#2563EB",
    }
    pie_data = [
        {"name": sev, "value": cnt, "itemStyle": {"color": colors[sev]}}
        for sev, cnt in counts.items()
    ]
    option: dict[str, Any] = {
        "tooltip": {"trigger": "item", "formatter": "{b}: {c} ({d}%)"},
        "legend": {"bottom": 0},
        "series": [
            {
                "name": "Severity",
                "type": "pie",
                "radius": ["48%", "74%"],
                "avoidLabelOverlap": True,
                "label": {"show": True, "formatter": "{b}: {c}"},
                "data": pie_data,
            }
        ],
    }
    return option, counts


def build_reav_heatmap_option(
    matrix: list[list[int]] = ILLUSTRATIVE_REAV_HEATMAP,
) -> dict[str, Any]:
    """6. Heatmap — REAV ensemble reviewer F1-scores across quality dimensions."""
    y_dims = list(reversed(REAV_HEATMAP_DIMENSIONS))
    rev_matrix = list(reversed(matrix))
    data = [
        [col_idx, row_idx, rev_matrix[row_idx][col_idx]]
        for row_idx in range(len(y_dims))
        for col_idx in range(len(REAV_HEATMAP_REVIEWERS))
    ]
    return {
        "tooltip": {"position": "top", "formatter": "{b}: F1 = {c}"},
        "grid": {"left": 135, "right": 24, "top": 24, "bottom": 68},
        "xAxis": {"type": "category", "data": list(REAV_HEATMAP_REVIEWERS), "splitArea": {"show": True}},
        "yAxis": {"type": "category", "data": y_dims, "splitArea": {"show": True}},
        "visualMap": {
            "type": "piecewise",
            "orient": "horizontal",
            "left": "center",
            "bottom": 0,
            "pieces": [
                {"max": 84, "label": "Below 85", "color": "#FEE2E2"},
                {"min": 85, "max": 89, "label": "85–89", "color": "#FEF3C7"},
                {"min": 90, "max": 94, "label": "90–94", "color": "#DBEAFE"},
                {"min": 95, "label": "95–100", "color": "#BBF7D0"},
            ],
        },
        "series": [
            {
                "name": "F1-score",
                "type": "heatmap",
                "data": data,
                "label": {"show": True, "color": "#0F172A", "fontWeight": "bold"},
                "emphasis": {"itemStyle": {"shadowBlur": 8, "shadowColor": "rgba(0,0,0,0.25)"}},
            }
        ],
    }


def build_iteration_trend_line_option(
    stages: tuple[str, ...] = ITERATION_STAGES,
    trends: dict[str, list[int]] = ILLUSTRATIVE_ITERATION_TRENDS,
) -> dict[str, Any]:
    """7. Line chart — Quality improvement across review and rework iterations."""
    colors = {
        "Manual SDLC": "#64748B",
        "Basic AI SDLC": "#D97706",
        "Proposed AI SDLC": "#2563EB",
    }
    return {
        "tooltip": {"trigger": "axis"},
        "legend": {"top": 0},
        "grid": {"left": 48, "right": 24, "top": 40, "bottom": 32},
        "xAxis": {"type": "category", "data": list(stages)},
        "yAxis": {"type": "value", "min": 40, "max": 100, "name": "Quality Score"},
        "series": [
            {
                "name": name,
                "type": "line",
                "smooth": True,
                "symbolSize": 8,
                "lineStyle": {"width": 3 if name == "Proposed AI SDLC" else 2, "color": colors.get(name, "#2563EB")},
                "itemStyle": {"color": colors.get(name, "#2563EB")},
                "label": {"show": True, "position": "top", "fontSize": 11},
                "data": values,
            }
            for name, values in trends.items()
        ],
    }


def build_effort_stacked_bar_option(
    effort_map: dict[str, list[float]] = ILLUSTRATIVE_EFFORT_HOURS,
) -> dict[str, Any]:
    """8. Stacked horizontal bar chart — Human effort (person-hours) by SDLC activity."""
    modes = list(reversed(list(effort_map.keys())))
    activity_colors = ["#2563EB", "#0284C7", "#16A34A", "#D97706", "#9333EA", "#DC2626"]
    series = []
    for idx, activity in enumerate(EFFORT_ACTIVITIES):
        series.append(
            {
                "name": activity,
                "type": "bar",
                "stack": "total",
                "itemStyle": {"color": activity_colors[idx % len(activity_colors)]},
                "label": {"show": True, "formatter": "{c}"},
                "data": [effort_map[m][idx] for m in modes],
            }
        )
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"bottom": 0},
        "grid": {"left": 135, "right": 32, "top": 20, "bottom": 52},
        "xAxis": {"type": "value", "name": "Person-Hours"},
        "yAxis": {"type": "category", "data": modes},
        "series": series,
    }


def build_reav_waterfall_option(
    steps: list[dict[str, Any]] = ILLUSTRATIVE_WATERFALL_STEPS,
) -> dict[str, Any]:
    """9. Waterfall chart — Progressive REAV finding consolidation and verification."""
    labels = [s["label"] for s in steps]
    bases: list[int] = []
    bars: list[dict[str, Any]] = []
    running = 0
    for step in steps:
        val = int(step["value"])
        kind = step["kind"]
        if kind in {"total", "subtotal"}:
            running = val
            bases.append(0)
            color = "#16A34A" if step["label"] == "Confirmed findings" else ("#2563EB" if kind == "total" else "#0284C7")
            bars.append({"value": val, "itemStyle": {"color": color}})
        else:
            delta = abs(val)
            running = max(0, running - delta)
            bases.append(running)
            color = "#D97706" if kind == "uncertain" else "#64748B"
            bars.append({"value": delta, "itemStyle": {"color": color}})

    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "grid": {"left": 48, "right": 24, "top": 32, "bottom": 42},
        "xAxis": {"type": "category", "data": labels, "axisLabel": {"interval": 0}},
        "yAxis": {"type": "value", "name": "Findings"},
        "series": [
            {
                "name": "Base",
                "type": "bar",
                "stack": "waterfall",
                "silent": True,
                "itemStyle": {"borderColor": "transparent", "color": "transparent"},
                "emphasis": {"itemStyle": {"borderColor": "transparent", "color": "transparent"}},
                "tooltip": {"show": False},
                "data": bases,
            },
            {
                "name": "Findings",
                "type": "bar",
                "stack": "waterfall",
                "label": {"show": True, "position": "top", "fontWeight": "bold"},
                "data": bars,
            },
        ],
    }
