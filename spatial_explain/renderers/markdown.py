"""Markdown rendering, sized for pasting into a pull request or issue."""

from __future__ import annotations

from typing import Any

from .. import spatial
from ..findings import Finding, Report, Severity
from ..model import PlanNode

SEVERITY_LABEL: dict[Severity, str] = {
    Severity.CRITICAL: "**critical**",
    Severity.WARNING: "**warning**",
    Severity.INFO: "info",
}


def render(report: Report, show_tree: bool = True) -> str:
    """Return the whole report as a Markdown document."""
    lines: list[str] = ["# Spatial EXPLAIN analysis", ""]
    lines.extend(_summary(report))
    lines.append("")
    if show_tree:
        lines.extend(_tree(report))
        lines.append("")
    lines.extend(_findings(report))
    return "\n".join(lines).rstrip() + "\n"


def _summary(report: Report) -> list[str]:
    """The summary table at the top of the document."""
    plan = report.plan
    counts = report.counts()
    total = plan.total_time()
    rows = [
        ("Source format", plan.source_format),
        ("Plan nodes", f"{len(plan.nodes())}"),
        ("ANALYZE data", "yes" if plan.analyzed else "no"),
        ("Planning time", f"{plan.planning_time:.3f} ms" if plan.planning_time else "n/a"),
        ("Execution time", f"{total:.3f} ms" if total is not None else "n/a"),
        (
            "Findings",
            ", ".join(f"{counts[s.value]} {s.value}" for s in Severity),
        ),
    ]
    lines = ["| | |", "| --- | --- |"]
    lines.extend(f"| {name} | {value} |" for name, value in rows)
    return lines


def _tree(report: Report) -> list[str]:
    """The annotated plan tree inside a fenced block."""
    lines = ["## Plan", "", "```"]
    for node in report.plan.nodes():
        indent = "  " * node.depth
        arrow = "-> " if node.depth else ""
        detail = _node_detail(node)
        lines.append(f"{indent}{arrow}{node.label}{detail}")
        for kind, expression in node.conditions().items():
            lines.append(f"{indent}   {kind}: {_collapse(expression)}")
        for finding in report.for_node(node):
            lines.append(f"{indent}   [{finding.severity.value}] {finding.id}")
    lines.append("```")
    return lines


def _node_detail(node: PlanNode) -> str:
    """The bracketed metrics appended to a node line."""
    parts: list[str] = []
    if node.exclusive_time is not None:
        parts.append(f"{node.exclusive_time:.2f}ms")
    estimate = node.plan_rows * (node.actual_loops or 1)
    if node.total_actual_rows is None:
        parts.append(f"est {estimate:,.0f} rows")
    else:
        parts.append(f"{node.total_actual_rows:,.0f} rows (est {estimate:,.0f})")
    if not node.buffers.is_empty():
        parts.append(f"buffers {node.buffers.shared_hit:,}/{node.buffers.shared_read:,}")
    return "  (" + ", ".join(parts) + ")" if parts else ""


def _findings(report: Report) -> list[str]:
    """One section per finding, most severe first."""
    if not report.findings:
        return ["## Findings", "", "No spatial issues detected in this plan."]
    lines = ["## Findings", ""]
    for index, finding in enumerate(report.findings, start=1):
        lines.extend(_finding(index, finding))
    return lines


def _finding(index: int, finding: Finding) -> list[str]:
    """Render a single finding as a Markdown subsection."""
    lines = [
        f"### {index}. {finding.title}",
        "",
        f"- Severity: {SEVERITY_LABEL[finding.severity]}",
        f"- Rule: `{finding.id}`",
        f"- Node: `{_collapse(finding.node_path)}`",
        "",
        finding.explanation,
        "",
    ]
    if finding.evidence:
        lines.append("| evidence | value |")
        lines.append("| --- | --- |")
        for key, value in finding.evidence.items():
            if value is None or value == {} or value == []:
                continue
            lines.append(f"| {key} | {_format_value(value)} |")
        lines.append("")
    lines.append(f"**Fix.** {finding.suggestion}")
    lines.append("")
    if finding.ddl:
        lines.extend(["```sql", finding.ddl, "```", ""])
    if finding.docs_url:
        lines.append(f"[Further reading on this topic]({finding.docs_url})")
        lines.append("")
    return lines


def _format_value(value: Any) -> str:
    """Render an evidence value as a single Markdown table cell."""
    if isinstance(value, dict):
        return "<br>".join(f"{key}: `{_collapse(str(item))}`" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(f"`{item}`" for item in value)
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, str):
        return f"`{_collapse(value)}`"
    return str(value)


def _collapse(text: str) -> str:
    """Collapse whitespace, shorten WKB literals and escape table pipes."""
    return " ".join(spatial.abbreviate(text).split()).replace("|", "\\|")
