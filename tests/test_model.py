"""Tests for the normalized plan model and its derived metrics."""

from __future__ import annotations

import pytest

from spatial_explain.model import Buffers, Plan, PlanNode


def test_total_actual_rows_multiplies_by_loops() -> None:
    node = PlanNode(node_type="Index Scan", actual_rows=3, actual_loops=250)
    assert node.total_actual_rows == 750


def test_total_actual_rows_is_none_without_analyze() -> None:
    assert PlanNode(node_type="Seq Scan").total_actual_rows is None


def test_total_actual_time_multiplies_by_loops() -> None:
    node = PlanNode(node_type="Index Scan", actual_total_time=0.4, actual_loops=100)
    assert node.total_actual_time == pytest.approx(40.0)


def test_parallel_nodes_do_not_multiply_time_by_workers() -> None:
    node = PlanNode(
        node_type="Parallel Seq Scan",
        parallel_aware=True,
        actual_total_time=8.0,
        actual_loops=3,
    )
    assert node.total_actual_time == pytest.approx(8.0)
    # Row counts are still per-worker averages and must be summed.
    node.actual_rows = 100
    assert node.total_actual_rows == 300


def test_exclusive_time_subtracts_children() -> None:
    child = PlanNode(node_type="Seq Scan", actual_total_time=6.0, actual_loops=1)
    parent = PlanNode(node_type="Sort", actual_total_time=10.0, actual_loops=1)
    parent.add_child(child)
    assert parent.exclusive_time == pytest.approx(4.0)
    assert child.exclusive_time == pytest.approx(6.0)


def test_exclusive_time_never_goes_negative() -> None:
    child = PlanNode(node_type="Seq Scan", actual_total_time=12.0, actual_loops=1)
    parent = PlanNode(node_type="Gather", actual_total_time=9.0, actual_loops=1)
    parent.add_child(child)
    assert parent.exclusive_time == 0.0


def test_misestimation_factor_is_symmetric() -> None:
    under = PlanNode(node_type="Seq Scan", plan_rows=10, actual_rows=1000, actual_loops=1)
    over = PlanNode(node_type="Seq Scan", plan_rows=1000, actual_rows=10, actual_loops=1)
    assert under.misestimation_factor == pytest.approx(100.0)
    assert over.misestimation_factor == pytest.approx(100.0)
    assert under.estimate_direction == "under"
    assert over.estimate_direction == "over"


def test_misestimation_floors_row_counts_at_one() -> None:
    node = PlanNode(node_type="Seq Scan", plan_rows=1, actual_rows=0, actual_loops=1)
    assert node.misestimation_factor == pytest.approx(1.0)
    assert node.estimate_direction == "over"


def test_estimate_direction_reports_exact_match() -> None:
    node = PlanNode(node_type="Seq Scan", plan_rows=5, actual_rows=5, actual_loops=1)
    assert node.estimate_direction == "exact"


def test_label_and_path_describe_position_in_tree() -> None:
    scan = PlanNode(node_type="Index Scan", index_name="roads_geom_idx", relation="roads", alias="r")
    root = PlanNode(node_type="Limit")
    root.add_child(scan)
    assert scan.label == "Index Scan using roads_geom_idx on roads r"
    assert scan.path == "Limit / Index Scan using roads_geom_idx on roads r"
    assert scan.depth == 1


def test_label_omits_alias_equal_to_relation() -> None:
    node = PlanNode(node_type="Seq Scan", relation="roads", alias="roads")
    assert node.label == "Seq Scan on roads"


def test_conditions_drops_empty_entries() -> None:
    node = PlanNode(node_type="Bitmap Heap Scan", filter="st_intersects(a, b)", index_cond=None)
    assert node.conditions() == {"Filter": "st_intersects(a, b)"}


def test_walk_and_descendants() -> None:
    leaf = PlanNode(node_type="Seq Scan")
    middle = PlanNode(node_type="Sort")
    middle.add_child(leaf)
    root = PlanNode(node_type="Limit")
    root.add_child(middle)
    assert [n.node_type for n in root.walk()] == ["Limit", "Sort", "Seq Scan"]
    assert [n.node_type for n in root.descendants()] == ["Sort", "Seq Scan"]


def test_buffers_ratios() -> None:
    buffers = Buffers(shared_hit=30, shared_read=70)
    assert buffers.total_shared == 100
    assert buffers.read_ratio == pytest.approx(0.7)
    assert not buffers.is_empty()
    assert Buffers().is_empty()
    assert Buffers().read_ratio == 0.0


def test_plan_helpers() -> None:
    child = PlanNode(node_type="Seq Scan", actual_total_time=8.0, actual_loops=1)
    root = PlanNode(node_type="Aggregate", actual_total_time=10.0, actual_loops=1)
    root.add_child(child)
    plan = Plan(root=root, execution_time=11.0)
    assert plan.analyzed is True
    assert len(plan.nodes()) == 2
    assert plan.total_time() == 11.0
    assert plan.max_exclusive_time() == pytest.approx(8.0)


def test_plan_total_time_falls_back_to_root_timing() -> None:
    root = PlanNode(node_type="Seq Scan", actual_total_time=4.0, actual_loops=1)
    assert Plan(root=root).total_time() == pytest.approx(4.0)


def test_unanalyzed_plan_reports_no_timings() -> None:
    plan = Plan(root=PlanNode(node_type="Seq Scan"))
    assert plan.analyzed is False
    assert plan.total_time() is None
    assert plan.max_exclusive_time() == 0.0
