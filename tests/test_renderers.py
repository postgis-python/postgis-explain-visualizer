"""Tests for the terminal, JSON and Markdown renderers."""

from __future__ import annotations

import io
import json
from typing import Callable

import pytest
from rich.console import Console

from spatial_explain import Plan, analyze
from spatial_explain.renderers import json_report, markdown, terminal


def capture(plan: Plan, width: int = 120, **kwargs: object) -> str:
    """Render ``plan`` to a plain string using a fixed-width console."""
    buffer = io.StringIO()
    console = Console(file=buffer, width=width, force_terminal=False, color_system=None)
    terminal.render(analyze(plan), console=console, **kwargs)  # type: ignore[arg-type]
    return buffer.getvalue()


# --- terminal ---------------------------------------------------------------


def test_terminal_output_contains_tree_findings_and_ddl(
    load_example: Callable[[str], Plan]
) -> None:
    output = capture(load_example("missing_gist_index.json"))
    assert "Seq Scan on parcels_noidx" in output
    assert "1 critical" in output
    assert "[x] missing-gist-index" in output
    assert "CREATE INDEX CONCURRENTLY parcels_noidx_geom_idx" in output
    assert "https://www.postgis-python.com/advanced-gist-indexing-optimization/" in output


def test_terminal_reports_a_clean_plan(load_example: Callable[[str], Plan]) -> None:
    output = capture(load_example("healthy_dwithin.json"))
    assert "No spatial issues detected" in output
    assert "0 critical" in output


def test_terminal_can_omit_the_tree(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("missing_gist_index.json")
    assert "buffers hit/read" in capture(plan)
    without_tree = capture(plan, show_tree=False)
    assert "buffers hit/read" not in without_tree
    assert "missing-gist-index" in without_tree


def test_terminal_notes_missing_analyze_data() -> None:
    from spatial_explain.model import PlanNode

    plan = Plan(root=PlanNode(node_type="Seq Scan", relation="roads", plan_rows=10))
    output = capture(plan)
    assert "(no ANALYZE data)" in output


def test_terminal_severity_markers_differ(load_example: Callable[[str], Plan]) -> None:
    warnings = capture(load_example("bitmap_recheck.txt"))
    assert "[!] loose-bbox-prefilter" in warnings
    criticals = capture(load_example("distance_join.txt"))
    assert "[x] st-distance-not-sargable" in criticals
    assert "[!] spatial-nested-loop" in criticals
    infos = capture(load_example("area_filter.txt"))
    assert "[i] function-filter-on-geometry" in infos


def test_bar_scales_with_the_slowest_node() -> None:
    assert terminal._bar(None, 10.0).plain.strip() == ""
    assert terminal._bar(5.0, 0.0).plain.strip() == ""
    assert terminal._bar(0.0, 10.0).plain.count("█") == 0
    assert terminal._bar(10.0, 10.0).plain.count("█") == 14
    assert 0 < terminal._bar(0.01, 10.0).plain.count("█") <= 2


def test_truncate_collapses_and_ellipsizes() -> None:
    assert terminal._truncate("a   b\n c", 40) == "a b c"
    assert terminal._truncate("x" * 50, 10) == "x" * 9 + "…"


def test_format_value_handles_each_evidence_shape() -> None:
    assert terminal._format_value({"a": 1, "b": 2}) == "a: 1; b: 2"
    assert terminal._format_value(["a", "b"]) == "a, b"
    assert terminal._format_value(1234.0) == "1,234"
    assert terminal._format_value(1234) == "1,234"
    assert terminal._format_value(0.25) == "0.25"


# --- JSON -------------------------------------------------------------------


def test_json_report_shape(load_example: Callable[[str], Plan]) -> None:
    document = json.loads(json_report.render(analyze(load_example("bitmap_recheck.txt"))))
    summary = document["summary"]
    assert summary["source_format"] == "text"
    assert summary["analyzed"] is True
    assert summary["node_count"] == 4
    assert summary["worst_severity"] == "warning"
    assert summary["counts"]["warning"] == 3
    assert summary["execution_time_ms"] == pytest.approx(3.606)

    ids = [finding["id"] for finding in document["findings"]]
    assert "loose-bbox-prefilter" in ids
    first = document["findings"][0]
    assert set(first) >= {"id", "severity", "title", "explanation", "suggestion", "evidence"}

    root = document["plan"]["root"]
    assert root["node_type"] == "Nested Loop"
    bitmap_heap_scan = root["children"][1]
    assert bitmap_heap_scan["buffers"]["shared_hit"] == 485
    assert "loose-bbox-prefilter" in bitmap_heap_scan["finding_ids"]
    assert bitmap_heap_scan["children"][0]["index_name"] == "roads_geom_idx"


def test_json_report_is_valid_for_a_clean_plan(load_example: Callable[[str], Plan]) -> None:
    document = json.loads(json_report.render(analyze(load_example("healthy_dwithin.json"))))
    assert document["findings"] == []
    assert document["summary"]["worst_severity"] is None


def test_json_report_is_stable_across_renders(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("knn_sort.json")
    assert json_report.render(analyze(plan)) == json_report.render(analyze(plan))


# --- Markdown ---------------------------------------------------------------


def test_markdown_contains_summary_tree_and_fix(load_example: Callable[[str], Plan]) -> None:
    text = markdown.render(analyze(load_example("missing_gist_index.json")))
    assert text.startswith("# Spatial EXPLAIN analysis")
    assert "| Source format | json |" in text
    assert "## Plan" in text
    assert "-> Seq Scan on parcels_noidx" in text
    assert "[critical] missing-gist-index" in text
    assert "### 1. Sequential scan with a spatial predicate" in text
    assert "**Fix.**" in text
    assert "```sql" in text
    assert (
        "[Further reading on this topic]"
        "(https://www.postgis-python.com/advanced-gist-indexing-optimization/)" in text
    )


def test_markdown_can_omit_the_tree(load_example: Callable[[str], Plan]) -> None:
    text = markdown.render(analyze(load_example("knn_sort.json")), show_tree=False)
    assert "## Plan" not in text
    assert "## Findings" in text


def test_markdown_reports_a_clean_plan(load_example: Callable[[str], Plan]) -> None:
    text = markdown.render(analyze(load_example("healthy_dwithin.json")))
    assert "No spatial issues detected in this plan." in text
    assert "0 critical, 0 warning, 0 info" in text


def test_markdown_escapes_pipes_in_conditions() -> None:
    from spatial_explain.model import PlanNode

    node = PlanNode(
        node_type="Seq Scan",
        relation="t",
        filter="st_intersects(t.geom, g) AND (a | b) > 0",
        plan_rows=1,
    )
    text = markdown.render(analyze(Plan(root=node)))
    assert "\\|" in text
    assert "(a \\| b)" in text


def test_markdown_formats_evidence_values() -> None:
    assert markdown._format_value(1500.0) == "1,500"
    assert markdown._format_value(1500) == "1,500"
    assert markdown._format_value(["a"]) == "`a`"
    assert markdown._format_value({"k": "v"}) == "k: `v`"
    assert markdown._format_value(0.5) == "0.5"
    assert markdown._format_value("a  b") == "`a b`"


def test_markdown_handles_an_unanalyzed_plan() -> None:
    from spatial_explain.model import PlanNode

    plan = Plan(root=PlanNode(node_type="Seq Scan", relation="roads", plan_rows=42))
    text = markdown.render(analyze(plan))
    assert "| ANALYZE data | no |" in text
    assert "| Execution time | n/a |" in text
    assert "est 42 rows" in text
