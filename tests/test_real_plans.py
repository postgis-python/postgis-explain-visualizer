"""Regression tests over plans captured from a live PostgreSQL 16 / PostGIS 3.4.

Every file under ``tests/fixtures/real_plans`` is genuine ``EXPLAIN (ANALYZE,
BUFFERS)`` output, captured in both JSON and text form from the same query. The
plans are checked in as static fixtures, so this module needs no database.

Each test here pins down a behaviour that only real output exposed: the box
operators PostGIS actually emits, the shape of a bitmap plan built from several
indexes, LIMIT-truncated scans, parallel workers, and the trailing ``Planning:``
and ``JIT:`` sections psql prints after the tree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import pytest

from spatial_explain import Plan
from spatial_explain.rules import analyze

#: Every fixture, with the finding ids its plan should produce.
EXPECTED_FINDINGS: dict[str, set[str]] = {
    "bbox_contains_operator": {"spatial-nested-loop", "spatial-row-misestimate"},
    "bbox_same_operator": set(),
    "bitmap_and_gist": {"spatial-row-misestimate"},
    "btree_bitmap_area_filter": {"function-filter-on-geometry"},
    "correlated_subplan": set(),
    "limit_terminated_knn": set(),
    "parallel_bitmap_heap": {"spatial-row-misestimate"},
}


def ids_for(plan: Plan) -> set[str]:
    """The set of finding ids the rule engine produces for ``plan``."""
    return {finding.id for finding in analyze(plan).findings}


@pytest.mark.parametrize("name, expected", sorted(EXPECTED_FINDINGS.items()))
@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_real_plan_findings(
    load_real_plan: Callable[[str], Plan], name: str, expected: set[str], suffix: str
) -> None:
    assert ids_for(load_real_plan(f"{name}.{suffix}")) == expected


@pytest.mark.parametrize("name", sorted(EXPECTED_FINDINGS))
def test_json_and_text_agree(load_real_plan: Callable[[str], Plan], name: str) -> None:
    """The two parsers must reach the same verdict on the same query."""
    assert ids_for(load_real_plan(f"{name}.json")) == ids_for(load_real_plan(f"{name}.txt"))


def test_every_fixture_is_paired(real_plans_dir: Path) -> None:
    json_plans = {path.stem for path in real_plans_dir.glob("*.json")}
    text_plans = {path.stem for path in real_plans_dir.glob("*.txt")}
    assert json_plans == text_plans == set(EXPECTED_FINDINGS)


# --- what real output taught us --------------------------------------------


@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_contains_box_operator_is_not_a_missing_prefilter(
    load_real_plan: Callable[[str], Plan], suffix: str
) -> None:
    """ST_Contains is index-assisted by ``~``, not ``&&``.

    Treating anything but ``&&`` as "no bounding-box prefilter" flagged a
    correctly indexed ST_Contains join as broken.
    """
    plan = load_real_plan(f"bbox_contains_operator.{suffix}")
    index_scan = next(node for node in plan.nodes() if node.index_cond and "~" in node.index_cond)
    assert index_scan.index_cond is not None and "~" in index_scan.index_cond
    assert "missing-bbox-operator" not in ids_for(plan)


@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_equals_box_operator_is_not_a_missing_prefilter(
    load_real_plan: Callable[[str], Plan], suffix: str
) -> None:
    """ST_Equals is index-assisted by ``~=``."""
    plan = load_real_plan(f"bbox_same_operator.{suffix}")
    assert any("~=" in (node.index_cond or "") for node in plan.nodes())
    assert ids_for(plan) == set()


@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_bbox_under_a_bitmap_and_still_counts(
    load_real_plan: Callable[[str], Plan], suffix: str
) -> None:
    """A BitmapAnd hides the ``&&`` two levels below the Bitmap Heap Scan."""
    plan = load_real_plan(f"bitmap_and_gist.{suffix}")
    assert any(node.node_type == "BitmapAnd" for node in plan.nodes())
    assert "missing-bbox-operator" not in ids_for(plan)


@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_limit_truncated_scan_is_not_a_misestimate(
    load_real_plan: Callable[[str], Plan], suffix: str
) -> None:
    """An index scan stopped by LIMIT looks like a huge over-estimate but is not."""
    plan = load_real_plan(f"limit_terminated_knn.{suffix}")
    scan = plan.root.children[0]
    assert scan.estimate_direction == "over"
    assert scan.misestimation_factor is not None and scan.misestimation_factor > 1000
    assert ids_for(plan) == set()


@pytest.mark.parametrize("suffix", ["json", "txt"])
def test_non_spatial_bitmap_is_not_a_loose_prefilter(
    load_real_plan: Callable[[str], Plan], suffix: str
) -> None:
    """Rows discarded after a btree bitmap are not a box-versus-geometry gap."""
    plan = load_real_plan(f"btree_bitmap_area_filter.{suffix}")
    scan = plan.root
    assert "Bitmap Heap Scan" in scan.node_type
    assert scan.rows_removed_by_filter == 9000
    assert ids_for(plan) == {"function-filter-on-geometry"}


def test_planning_section_does_not_overwrite_the_last_node(
    load_real_plan: Callable[[str], Plan]
) -> None:
    """psql prints ``Planning:`` with its own ``Buffers:`` line after the tree."""
    text = load_real_plan("bitmap_and_gist.txt")
    json_plan = load_real_plan("bitmap_and_gist.json")
    last_text = text.nodes()[-1]
    last_json = json_plan.nodes()[-1]
    assert last_text.node_type == last_json.node_type == "Bitmap Index Scan"
    assert last_text.buffers.total_shared == last_json.buffers.total_shared


def test_jit_and_worker_sections_are_ignored(real_plans_dir: Path) -> None:
    """JIT timings and per-worker lines must not become node details."""
    raw = (real_plans_dir / "parallel_bitmap_heap.txt").read_text(encoding="utf-8")
    assert "JIT:" in raw or "Workers Launched" in raw
    from spatial_explain.parsers import text_plan

    plan = text_plan.parse(raw)
    assert all(node.total_cost > 0 for node in plan.nodes())
    assert plan.execution_time is not None


def test_parallel_scan_totals_rows_across_workers(
    load_real_plan: Callable[[str], Plan]
) -> None:
    """``loops`` counts workers on a parallel-aware node, so rows are per worker."""
    plan = load_real_plan("parallel_bitmap_heap.txt")
    scan = next(node for node in plan.nodes() if node.node_type.startswith("Parallel Bitmap Heap"))
    assert scan.parallel_aware is True
    assert scan.actual_loops is not None and scan.actual_loops > 1
    assert scan.total_actual_rows == scan.actual_rows * scan.actual_loops


def test_correlated_subplan_keeps_its_own_subtree(
    load_real_plan: Callable[[str], Plan]
) -> None:
    """A ``SubPlan N`` header sits between the outer node and the subplan tree."""
    plan = load_real_plan("correlated_subplan.txt")
    assert [node.node_type for node in plan.nodes()] == [
        "Index Scan",
        "Aggregate",
        "Bitmap Heap Scan",
        "Bitmap Index Scan",
    ]
    subplan_scan = plan.nodes()[2]
    assert subplan_scan.relation == "sensors"
    assert subplan_scan.actual_loops == 16


def test_unqualified_column_still_yields_ddl(load_real_plan: Callable[[str], Plan]) -> None:
    """EXPLAIN omits the alias when one relation is in scope; DDL must still name it."""
    from spatial_explain import spatial

    plan = load_real_plan("btree_bitmap_area_filter.txt")
    assert plan.root.filter is not None and "st_area(geom)" in plan.root.filter
    assert spatial.guess_geometry_column(plan.root.filter, "parcels") == "geom"
