"""Rich terminal rendering: annotated plan tree plus a findings section."""

from __future__ import annotations

from typing import Optional

from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.rule import Rule as HorizontalRule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .. import spatial
from ..findings import Finding, Report, Severity
from ..model import PlanNode

SEVERITY_STYLE: dict[Severity, str] = {
    Severity.CRITICAL: "bold red",
    Severity.WARNING: "yellow",
    Severity.INFO: "cyan",
}

SEVERITY_MARKER: dict[Severity, str] = {
    Severity.CRITICAL: "x",
    Severity.WARNING: "!",
    Severity.INFO: "i",
}

_BAR_WIDTH = 14
_BAR_FULL = "█"
_BAR_EMPTY = "░"


def render(report: Report, console: Optional[Console] = None, show_tree: bool = True) -> None:
    """Write the full annotated report to ``console`` (or a fresh stdout one)."""
    console = console or Console()
    console.print(_header(report))
    if show_tree:
        console.print()
        console.print(_tree_table(report))
    console.print()
    console.print(_findings_section(report))


def _header(report: Report) -> RenderableType:
    """One-line summary of the plan and the counts of what was found."""
    plan = report.plan
    parts = Text()
    parts.append("EXPLAIN plan", style="bold")
    parts.append(f"  format={plan.source_format}")
    parts.append(f"  nodes={len(plan.nodes())}")
    if plan.planning_time is not None:
        parts.append(f"  planning={plan.planning_time:.3f}ms")
    total = plan.total_time()
    if total is not None:
        parts.append(f"  execution={total:.3f}ms")
    if not plan.analyzed:
        parts.append("  (no ANALYZE data)", style="dim")

    counts = report.counts()
    tally = Text("  ")
    for severity in Severity:
        count = counts[severity.value]
        style = SEVERITY_STYLE[severity] if count else "dim"
        tally.append(f"{count} {severity.value}  ", style=style)
    return Group(parts, tally)


def _tree_table(report: Report) -> Table:
    """The plan tree with timing bars, row counts, buffers and finding markers."""
    table = Table(box=None, pad_edge=False, show_header=True, header_style="dim", expand=True)
    table.add_column("plan", overflow="ellipsis", no_wrap=True, ratio=1)
    table.add_column("time", justify="right", no_wrap=True)
    table.add_column("", no_wrap=True)
    table.add_column("rows (est)", justify="right", no_wrap=True)
    table.add_column("buffers hit/read", justify="right", no_wrap=True)

    scale = report.plan.max_exclusive_time()
    for node in report.plan.nodes():
        table.add_row(*_node_row(node, report, scale))
        for kind, expression in node.conditions().items():
            table.add_row(_condition_text(node, kind, expression), "", "", "", "")
        for finding in report.for_node(node):
            table.add_row(_marker_text(node, finding), "", "", "", "")
    return table


def _node_row(node: PlanNode, report: Report, scale: float) -> tuple[RenderableType, ...]:
    """Build the five cells describing one plan node."""
    findings = report.for_node(node)
    label = Text("  " * node.depth)
    if node.depth:
        label.append("-> ", style="dim")
    style = SEVERITY_STYLE[findings[0].severity] if findings else "bold"
    label.append(node.label, style=style)

    exclusive = node.exclusive_time
    time_cell = Text(f"{exclusive:.2f}ms" if exclusive is not None else "-", style="dim")
    bar_cell = _bar(exclusive, scale)

    rows = node.total_actual_rows
    estimate = node.plan_rows * (node.actual_loops or 1)
    if rows is None:
        rows_cell = Text(f"({estimate:,.0f})", style="dim")
    else:
        factor = node.misestimation_factor or 1.0
        rows_style = "yellow" if factor >= 10 else "dim"
        rows_cell = Text(f"{rows:,.0f} ({estimate:,.0f})", style=rows_style)

    if node.buffers.is_empty():
        buffer_cell = Text("-", style="dim")
    else:
        buffer_cell = Text(
            f"{node.buffers.shared_hit:,}/{node.buffers.shared_read:,}",
            style="yellow" if node.buffers.read_ratio >= 0.5 else "dim",
        )
    return (label, time_cell, bar_cell, rows_cell, buffer_cell)


def _bar(value: Optional[float], scale: float) -> Text:
    """A proportional block bar for a node's exclusive time."""
    if value is None or scale <= 0:
        return Text(" " * _BAR_WIDTH)
    filled = max(1, round(_BAR_WIDTH * value / scale)) if value > 0 else 0
    share = value / scale
    style = "red" if share >= 0.5 else "yellow" if share >= 0.2 else "green"
    bar = Text(_BAR_FULL * filled, style=style)
    bar.append(_BAR_EMPTY * (_BAR_WIDTH - filled), style="dim")
    return bar


def _condition_text(node: PlanNode, kind: str, expression: str) -> Text:
    """An indented, truncated condition line beneath its node."""
    text = Text("  " * node.depth + "   ")
    text.append(f"{kind}: ", style="dim")
    text.append(_truncate(spatial.abbreviate(expression), 120), style="dim italic")
    return text


def _marker_text(node: PlanNode, finding: Finding) -> Text:
    """The inline ``[x] rule-id`` marker attached to a node."""
    style = SEVERITY_STYLE[finding.severity]
    text = Text("  " * node.depth + "   ")
    text.append(f"[{SEVERITY_MARKER[finding.severity]}] ", style=style)
    text.append(finding.id, style=f"{style} bold")
    text.append(f" - {finding.title}", style=style)
    return text


def _findings_section(report: Report) -> RenderableType:
    """Panels for every finding, most severe first, or a clean-plan note."""
    if not report.findings:
        return Panel(
            Text("No spatial issues detected in this plan.", style="green"),
            title="findings",
            border_style="green",
        )
    panels: list[RenderableType] = [HorizontalRule("findings", style="dim")]
    for index, finding in enumerate(report.findings, start=1):
        panels.append(_finding_panel(index, finding))
    return Group(*panels)


def _finding_panel(index: int, finding: Finding) -> Panel:
    """One finding rendered as a titled panel with evidence and a fix."""
    style = SEVERITY_STYLE[finding.severity]
    body: list[RenderableType] = [Text(finding.explanation)]

    if finding.evidence:
        evidence = Table(box=None, pad_edge=False, show_header=False)
        evidence.add_column(style="dim", no_wrap=True)
        evidence.add_column(overflow="fold")
        for key, value in finding.evidence.items():
            if value is None or value == {} or value == []:
                continue
            evidence.add_row(key, _format_value(value))
        body.append(Text())
        body.append(evidence)

    body.append(Text())
    fix = Text("fix  ", style="bold green")
    fix.append(finding.suggestion, style="green")
    body.append(fix)

    if finding.ddl:
        body.append(Text())
        body.append(Syntax(finding.ddl, "sql", background_color="default", word_wrap=True))
    if finding.docs_url:
        docs = Text("docs ", style="bold blue")
        docs.append(finding.docs_url, style="blue underline")
        body.append(Text())
        body.append(docs)

    title = Text(f"{index}. ", style="bold")
    title.append(f"[{finding.severity.value}] ", style=style)
    title.append(finding.title, style="bold")
    return Panel(
        Group(*body),
        title=title,
        title_align="left",
        subtitle=Text(f"{finding.id} @ {_truncate(finding.node_path, 80)}", style=style),
        subtitle_align="left",
        border_style=style,
        padding=(0, 1),
    )


def _format_value(value: object) -> str:
    """Render an evidence value compactly for the terminal."""
    if isinstance(value, dict):
        return "; ".join(
            f"{key}: {_truncate(spatial.abbreviate(str(item)), 80)}"
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    if isinstance(value, int):
        return f"{value:,}"
    return _truncate(spatial.abbreviate(str(value)), 200)


def _truncate(text: str, limit: int) -> str:
    """Shorten ``text`` to ``limit`` characters with an ellipsis."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"
