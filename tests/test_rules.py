"""Tests for the individual diagnostic rules and the engine that runs them."""

from __future__ import annotations

from typing import Callable

import pytest

from spatial_explain import Plan, PlanNode, Severity, analyze
from spatial_explain.findings import Diagnosis
from spatial_explain.rules import (
    RULES,
    Context,
    Rule,
    Thresholds,
    cold_cache_reads,
    function_filter_on_geometry,
    knn_without_index,
    loose_bbox_prefilter,
    missing_bbox_operator,
    missing_gist_index,
    spatial_nested_loop,
    spatial_row_misestimate,
    st_distance_not_sargable,
    transform_defeats_index,
)

POLYGON = "'0103000020E6100000'::geometry"


def context(node: PlanNode, **overrides: float) -> Context:
    """Build a rule context around ``node`` with optional threshold overrides."""
    return Context(plan=Plan(root=node), thresholds=Thresholds(**overrides))  # type: ignore[arg-type]


# --- missing-gist-index -----------------------------------------------------


def test_missing_gist_index_fires_on_seq_scan_with_exact_predicate() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="buildings",
        alias="b",
        filter=f"st_intersects(b.geom, {POLYGON})",
        plan_rows=500,
        actual_rows=1200,
        actual_loops=1,
        rows_removed_by_filter=900_000,
    )
    diagnosis = missing_gist_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl == (
        "CREATE INDEX CONCURRENTLY buildings_geom_idx\n    ON buildings USING GIST (geom);"
    )
    assert diagnosis.evidence["predicates"] == ["st_intersects"]
    assert diagnosis.evidence["rows_removed_by_filter"] == 900_000


def test_missing_gist_index_fires_on_bare_bbox_operator() -> None:
    node = PlanNode(node_type="Seq Scan", relation="t", filter=f"(t.geom && {POLYGON})")
    diagnosis = missing_gist_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["predicates"] == ["&&"]


def test_missing_gist_index_without_inferable_column_emits_no_ddl() -> None:
    node = PlanNode(node_type="Seq Scan", relation="t", filter=f"st_contains(f(x), {POLYGON})")
    diagnosis = missing_gist_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl is None
    assert "could not be inferred" in diagnosis.suggestion


def test_missing_gist_index_defers_to_the_transform_rule() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="t",
        filter=f"st_dwithin(st_transform(t.geom, 4326), {POLYGON}, 0.01)",
    )
    assert missing_gist_index(node, context(node)) is None
    assert transform_defeats_index(node, context(node)) is not None


@pytest.mark.parametrize(
    "node",
    [
        PlanNode(node_type="Index Scan", relation="t", filter="st_intersects(t.geom, g)"),
        PlanNode(node_type="Seq Scan", relation="t", filter="(t.id = 5)"),
        PlanNode(node_type="Seq Scan", relation="t"),
    ],
)
def test_missing_gist_index_stays_quiet(node: PlanNode) -> None:
    assert missing_gist_index(node, context(node)) is None


# --- spatial-row-misestimate ------------------------------------------------


def test_misestimate_fires_on_large_underestimate() -> None:
    node = PlanNode(
        node_type="Bitmap Index Scan",
        index_cond=f"(p.geom && {POLYGON})",
        plan_rows=1188,
        actual_rows=43096,
        actual_loops=1,
    )
    diagnosis = spatial_row_misestimate(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["direction"] == "under"
    assert diagnosis.evidence["factor"] == pytest.approx(36.3, abs=0.1)
    assert "ANALYZE" in diagnosis.suggestion


def test_misestimate_ignores_small_row_counts() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        filter=f"st_intersects(g, {POLYGON})",
        plan_rows=1,
        actual_rows=40,
        actual_loops=1,
    )
    assert spatial_row_misestimate(node, context(node)) is None


def test_misestimate_ignores_pass_through_nodes() -> None:
    node = PlanNode(
        node_type="Sort",
        order_by="(g <-> p)",
        plan_rows=500_000,
        actual_rows=10,
        actual_loops=1,
    )
    assert spatial_row_misestimate(node, context(node)) is None


def test_misestimate_needs_analyze_data() -> None:
    node = PlanNode(node_type="Seq Scan", filter=f"st_intersects(g, {POLYGON})", plan_rows=1)
    assert spatial_row_misestimate(node, context(node)) is None


def test_misestimate_threshold_is_configurable() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        filter=f"st_intersects(g, {POLYGON})",
        plan_rows=100,
        actual_rows=400,
        actual_loops=1,
    )
    assert spatial_row_misestimate(node, context(node)) is None
    assert spatial_row_misestimate(node, context(node, misestimation_factor=3.0)) is not None


# --- st-distance-not-sargable -----------------------------------------------


def test_st_distance_filter_is_reported_with_a_rewrite() -> None:
    node = PlanNode(
        node_type="Nested Loop",
        join_filter="(st_distance(c.geog, s.geog) < '5000'::double precision)",
        actual_rows=6127,
        actual_loops=1,
        rows_removed_by_join_filter=5_735_873,
    )
    diagnosis = st_distance_not_sargable(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["rewrite"] == "ST_DWithin(c.geog, s.geog, '5000'::double precision)"
    assert diagnosis.evidence["condition_kind"] == "Join Filter"


def test_st_distance_rule_falls_back_when_arity_is_odd() -> None:
    node = PlanNode(node_type="Seq Scan", filter="(st_distance(g) < 10)")
    diagnosis = st_distance_not_sargable(node, context(node))
    assert diagnosis is not None
    assert "<geom_a>" in diagnosis.evidence["rewrite"]


def test_st_distance_rule_ignores_dwithin() -> None:
    node = PlanNode(node_type="Seq Scan", filter="st_dwithin(a.geom, b.geom, 500)")
    assert st_distance_not_sargable(node, context(node)) is None


# --- loose-bbox-prefilter ---------------------------------------------------


def bitmap_heap(**kwargs: object) -> PlanNode:
    """A Bitmap Heap Scan with a spatial recheck condition."""
    defaults: dict[str, object] = {
        "node_type": "Bitmap Heap Scan",
        "relation": "parcels",
        "alias": "p",
        "recheck_cond": f"(p.geom && {POLYGON})",
        "actual_loops": 1,
    }
    defaults.update(kwargs)
    return PlanNode(**defaults)  # type: ignore[arg-type]


def test_loose_prefilter_fires_when_most_candidates_are_discarded() -> None:
    node = bitmap_heap(actual_rows=1204, rows_removed_by_filter=41892, heap_blocks_lossy=2411)
    diagnosis = loose_bbox_prefilter(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["candidate_rows"] == 43096
    assert diagnosis.evidence["discard_ratio"] == pytest.approx(0.972, abs=0.001)
    assert "ST_Subdivide" in diagnosis.suggestion


def test_loose_prefilter_counts_index_recheck_removals() -> None:
    node = bitmap_heap(actual_rows=100, rows_removed_by_index_recheck=900)
    diagnosis = loose_bbox_prefilter(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["rows_removed_by_index_recheck"] == 900


def test_loose_prefilter_ignores_a_tight_index() -> None:
    node = bitmap_heap(actual_rows=874, rows_removed_by_filter=61)
    assert loose_bbox_prefilter(node, context(node)) is None


def test_loose_prefilter_ignores_non_spatial_and_non_bitmap_nodes() -> None:
    plain = bitmap_heap(recheck_cond="(p.id = 4)", actual_rows=1, rows_removed_by_filter=99999)
    assert loose_bbox_prefilter(plain, context(plain)) is None
    seq = PlanNode(node_type="Seq Scan", filter=f"st_intersects(g, {POLYGON})")
    assert loose_bbox_prefilter(seq, context(seq)) is None


def test_loose_prefilter_ignores_zero_candidate_rows() -> None:
    node = bitmap_heap(actual_rows=0)
    assert loose_bbox_prefilter(node, context(node)) is None


# --- missing-bbox-operator --------------------------------------------------


def test_missing_bbox_operator_fires_on_join_filter() -> None:
    node = PlanNode(node_type="Nested Loop", join_filter="st_contains(z.geom, p.geom)")
    diagnosis = missing_bbox_operator(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["predicates"] == ["st_contains"]


def test_missing_bbox_operator_accepts_a_box_test_on_a_child() -> None:
    child = PlanNode(node_type="Bitmap Index Scan", index_cond=f"(p.geom && {POLYGON})")
    node = PlanNode(node_type="Bitmap Heap Scan", filter="st_contains(z.geom, p.geom)")
    node.add_child(child)
    assert missing_bbox_operator(node, context(node)) is None


def test_missing_bbox_operator_accepts_a_box_test_on_the_node() -> None:
    node = PlanNode(
        node_type="Bitmap Heap Scan",
        recheck_cond=f"(p.geom && {POLYGON})",
        filter="st_contains(z.geom, p.geom)",
    )
    assert missing_bbox_operator(node, context(node)) is None


def test_missing_bbox_operator_ignores_dwithin_and_seq_scans() -> None:
    dwithin = PlanNode(node_type="Nested Loop", join_filter="st_dwithin(a.geom, b.geom, 5)")
    assert missing_bbox_operator(dwithin, context(dwithin)) is None
    seq = PlanNode(node_type="Seq Scan", filter="st_contains(a.geom, b.geom)")
    assert missing_bbox_operator(seq, context(seq)) is None
    bare = PlanNode(node_type="Nested Loop")
    assert missing_bbox_operator(bare, context(bare)) is None


# --- knn-without-index ------------------------------------------------------


def test_knn_rule_fires_on_a_sort_and_infers_ddl() -> None:
    scan = PlanNode(node_type="Seq Scan", relation="stops", alias="s", actual_rows=500_000)
    node = PlanNode(
        node_type="Sort",
        sort_key=(f"((s.geom <-> {POLYGON}))",),
        actual_rows=10,
        actual_loops=1,
        actual_total_time=611.0,
    )
    node.add_child(scan)
    diagnosis = knn_without_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl == "CREATE INDEX CONCURRENTLY stops_geom_idx\n    ON stops USING GIST (geom);"
    assert diagnosis.evidence["source_relation"] == "stops"


def test_knn_rule_stays_quiet_when_an_index_scan_orders_the_rows() -> None:
    scan = PlanNode(node_type="Index Scan", relation="stops", order_by=f"(s.geom <-> {POLYGON})")
    node = PlanNode(node_type="Sort", sort_key=(f"((s.geom <-> {POLYGON}))", "s.id"))
    node.add_child(scan)
    assert knn_without_index(node, context(node)) is None


def test_knn_rule_ignores_plain_sorts_and_other_nodes() -> None:
    plain = PlanNode(node_type="Sort", sort_key=("s.id",))
    assert knn_without_index(plain, context(plain)) is None
    scan = PlanNode(node_type="Seq Scan", order_by=f"(s.geom <-> {POLYGON})")
    assert knn_without_index(scan, context(scan)) is None


def test_knn_rule_uses_order_by_when_sort_key_is_absent() -> None:
    node = PlanNode(node_type="Incremental Sort", order_by=f"((geom <-> {POLYGON}))")
    diagnosis = knn_without_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl is None


# --- spatial-nested-loop ----------------------------------------------------


def nested_loop(outer_rows: float, **kwargs: object) -> PlanNode:
    """A spatial Nested Loop driven by ``outer_rows`` outer rows."""
    outer = PlanNode(node_type="Seq Scan", relation="customers", actual_rows=outer_rows, actual_loops=1)
    defaults: dict[str, object] = {
        "node_type": "Nested Loop",
        "join_filter": "st_dwithin(c.geog, s.geog, 5000)",
        "actual_loops": 1,
    }
    defaults.update(kwargs)
    node = PlanNode(**defaults)  # type: ignore[arg-type]
    node.add_child(outer)
    return node


def test_spatial_nested_loop_fires_on_a_large_outer_side() -> None:
    node = nested_loop(24_000, actual_total_time=19_842.5, rows_removed_by_join_filter=5_735_873)
    diagnosis = spatial_nested_loop(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["outer_rows"] == 24_000
    assert diagnosis.evidence["rows_removed_by_join_filter"] == 5_735_873


def test_spatial_nested_loop_respects_the_threshold() -> None:
    node = nested_loop(42)
    assert spatial_nested_loop(node, context(node)) is None
    assert spatial_nested_loop(node, context(node, nested_loop_rows=10)) is not None


def test_spatial_nested_loop_detects_spatial_inner_index_conditions() -> None:
    node = nested_loop(5_000, join_filter=None)
    node.children[0].actual_rows = 5_000
    inner = PlanNode(node_type="Index Scan", index_cond=f"(s.geom && {POLYGON})")
    node.add_child(inner)
    assert spatial_nested_loop(node, context(node)) is not None


def test_spatial_nested_loop_ignores_non_spatial_and_childless_joins() -> None:
    plain = nested_loop(50_000, join_filter="(a.id = b.id)")
    assert spatial_nested_loop(plain, context(plain)) is None
    childless = PlanNode(node_type="Nested Loop", join_filter="st_dwithin(a, b, 1)")
    assert spatial_nested_loop(childless, context(childless)) is None


def test_spatial_nested_loop_falls_back_to_estimates_without_analyze() -> None:
    outer = PlanNode(node_type="Seq Scan", plan_rows=90_000)
    node = PlanNode(node_type="Nested Loop", join_filter="st_dwithin(a.geom, b.geom, 5)")
    node.add_child(outer)
    diagnosis = spatial_nested_loop(node, context(node))
    assert diagnosis is not None
    assert diagnosis.evidence["outer_rows"] == 90_000


# --- cold-cache-reads -------------------------------------------------------


def test_cold_cache_uses_exclusive_buffers() -> None:
    child = PlanNode(node_type="Seq Scan")
    child.buffers.shared_read = 9_000
    child.buffers.shared_hit = 100
    parent = PlanNode(node_type="Gather")
    parent.buffers.shared_read = 9_000
    parent.buffers.shared_hit = 100
    parent.add_child(child)
    assert cold_cache_reads(parent, context(parent)) is None
    diagnosis = cold_cache_reads(child, context(child))
    assert diagnosis is not None
    assert diagnosis.evidence["shared_read_blocks"] == 9_000


def test_cold_cache_escalates_to_warning_when_nearly_all_misses() -> None:
    node = PlanNode(node_type="Seq Scan")
    node.buffers.shared_read = 98_341
    node.buffers.shared_hit = 1_284
    diagnosis = cold_cache_reads(node, context(node))
    assert diagnosis is not None
    assert diagnosis.severity is Severity.WARNING


def test_cold_cache_stays_informational_for_a_moderate_miss_rate() -> None:
    node = PlanNode(node_type="Seq Scan")
    node.buffers.shared_read = 6_000
    node.buffers.shared_hit = 5_000
    diagnosis = cold_cache_reads(node, context(node))
    assert diagnosis is not None
    assert diagnosis.severity is Severity.INFO


def test_cold_cache_ignores_warm_and_uninstrumented_nodes() -> None:
    warm = PlanNode(node_type="Seq Scan")
    warm.buffers.shared_hit = 50_000
    warm.buffers.shared_read = 2_000
    assert cold_cache_reads(warm, context(warm)) is None
    bare = PlanNode(node_type="Seq Scan")
    assert cold_cache_reads(bare, context(bare)) is None


# --- function-filter-on-geometry --------------------------------------------


def test_function_filter_suggests_an_expression_index() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="parcels",
        alias="p",
        filter="(st_area(p.geom) > '500'::double precision)",
        actual_rows=240_190,
        actual_loops=1,
        rows_removed_by_filter=41_288,
    )
    diagnosis = function_filter_on_geometry(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl == (
        "CREATE INDEX CONCURRENTLY parcels_st_area_geom_idx\n"
        "    ON parcels ((st_area(geom)));"
    )
    assert diagnosis.evidence["function"] == "st_area"


def test_function_filter_ignores_indexable_predicates_and_literals() -> None:
    predicate = PlanNode(node_type="Seq Scan", relation="t", filter="st_intersects(t.geom, g)")
    assert function_filter_on_geometry(predicate, context(predicate)) is None
    literal = PlanNode(node_type="Seq Scan", relation="t", filter=f"st_area({POLYGON}) > 3")
    assert function_filter_on_geometry(literal, context(literal)) is None


def test_function_filter_needs_enough_discarded_rows() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="t",
        filter="(st_npoints(t.geom) > 100)",
        actual_rows=10,
        actual_loops=1,
        rows_removed_by_filter=5,
    )
    assert function_filter_on_geometry(node, context(node)) is None
    assert function_filter_on_geometry(node, context(node, function_filter_min_rows=1)) is not None


def test_function_filter_reports_unanalyzed_plans() -> None:
    node = PlanNode(node_type="Seq Scan", relation="t", filter="(st_npoints(t.geom) > 100)")
    assert function_filter_on_geometry(node, context(node)) is not None


def test_function_filter_ignores_nodes_without_a_filter() -> None:
    node = PlanNode(node_type="Sort", filter="(st_area(p.geom) > 5)")
    assert function_filter_on_geometry(node, context(node)) is None


# --- transform-defeats-index ------------------------------------------------


def test_transform_rule_emits_expression_index_ddl() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="sensor_readings",
        alias="r",
        filter=f"st_dwithin(st_transform(r.geom, 4326), {POLYGON}, 0.01)",
    )
    diagnosis = transform_defeats_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl is not None
    assert "ST_Transform(geom, 4326)" in diagnosis.ddl
    assert diagnosis.evidence["target_srid"] == "4326"


def test_transform_rule_ignores_transformed_constants() -> None:
    node = PlanNode(
        node_type="Seq Scan",
        relation="t",
        filter=f"(t.geom && st_transform({POLYGON}, 3857))",
    )
    assert transform_defeats_index(node, context(node)) is None


def test_transform_rule_reports_other_wrappers_without_ddl() -> None:
    node = PlanNode(node_type="Index Scan", index_cond="(st_centroid(t.geom) && g)")
    diagnosis = transform_defeats_index(node, context(node))
    assert diagnosis is not None
    assert diagnosis.ddl is None
    assert diagnosis.evidence["function"] == "st_centroid"


def test_transform_rule_ignores_clean_conditions() -> None:
    node = PlanNode(node_type="Index Scan", index_cond=f"(t.geom && {POLYGON})")
    assert transform_defeats_index(node, context(node)) is None


# --- engine -----------------------------------------------------------------


def test_registry_ids_are_unique_and_documented() -> None:
    ids = [entry.id for entry in RULES]
    assert len(ids) == len(set(ids))
    assert len(ids) >= 10
    for entry in RULES:
        assert entry.docs_url is None or entry.docs_url.startswith("https://")
        assert entry.title and entry.check.__doc__


def test_analyze_orders_findings_by_severity(load_example: Callable[[str], Plan]) -> None:
    report = analyze(load_example("distance_join.txt"))
    assert [f.id for f in report.findings] == [
        "st-distance-not-sargable",
        "spatial-nested-loop",
        "spatial-row-misestimate",
    ]
    assert report.worst_severity() is Severity.CRITICAL
    assert report.counts() == {"critical": 1, "warning": 2, "info": 0}


def test_analyze_indexes_findings_by_node(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("missing_gist_index.json")
    report = analyze(plan)
    scan = plan.root.children[0]
    assert {f.id for f in report.for_node(scan)} == {"missing-gist-index"}
    assert report.for_node(plan.root) == []


def test_analyze_finds_nothing_in_a_healthy_plan(load_example: Callable[[str], Plan]) -> None:
    report = analyze(load_example("healthy_dwithin.json"))
    assert report.findings == []
    assert report.worst_severity() is None
    assert report.exceeds(Severity.INFO) is False


def test_analyze_honours_disabled_rules(load_example: Callable[[str], Plan]) -> None:
    report = analyze(load_example("distance_join.txt"), disabled={"st-distance-not-sargable"})
    assert [f.id for f in report.findings] == [
        "spatial-nested-loop",
        "spatial-row-misestimate",
    ]


def test_analyze_accepts_a_custom_rule_list() -> None:
    calls: list[str] = []

    def check(node: PlanNode, ctx: Context) -> Diagnosis | None:
        calls.append(node.node_type)
        return Diagnosis(explanation="e", suggestion="s") if node.node_type == "Sort" else None

    custom = Rule(id="custom", title="Custom", severity=Severity.INFO, check=check)
    root = PlanNode(node_type="Limit")
    root.add_child(PlanNode(node_type="Sort"))
    report = analyze(Plan(root=root), rules=[custom])
    assert calls == ["Limit", "Sort"]
    assert [f.id for f in report.findings] == ["custom"]
    assert report.findings[0].node_path == "Limit / Sort"


def test_exceeds_compares_against_the_threshold(load_example: Callable[[str], Plan]) -> None:
    report = analyze(load_example("bitmap_recheck.txt"))
    assert report.exceeds(Severity.CRITICAL) is False
    assert report.exceeds(Severity.WARNING) is True
    assert report.exceeds(Severity.INFO) is True


def test_severity_ordering_helpers() -> None:
    assert Severity.CRITICAL.at_least(Severity.WARNING) is True
    assert Severity.INFO.at_least(Severity.WARNING) is False
    assert Severity.WARNING.at_least(Severity.WARNING) is True


@pytest.mark.parametrize(
    "example, expected",
    [
        ("healthy_dwithin.json", set()),
        ("missing_gist_index.json", {"missing-gist-index"}),
        ("knn_sort.json", {"knn-without-index"}),
        ("bitmap_recheck.txt", {"loose-bbox-prefilter", "spatial-row-misestimate"}),
        (
            "distance_join.txt",
            {"st-distance-not-sargable", "spatial-nested-loop", "spatial-row-misestimate"},
        ),
        ("unindexed_geometry_column.txt", {"missing-bbox-operator"}),
        ("area_filter.txt", {"function-filter-on-geometry"}),
        ("cold_index_scan.json", {"cold-cache-reads"}),
        ("srid_transform.json", {"transform-defeats-index", "spatial-row-misestimate"}),
    ],
)
def test_examples_produce_their_documented_findings(
    load_example: Callable[[str], Plan], example: str, expected: set[str]
) -> None:
    report = analyze(load_example(example))
    assert {finding.id for finding in report.findings} == expected


def test_every_registered_rule_fires_on_at_least_one_example(
    load_example: Callable[[str], Plan], examples_dir
) -> None:
    seen: set[str] = set()
    for path in sorted(examples_dir.iterdir()):
        seen |= {finding.id for finding in analyze(load_example(path.name)).findings}
    assert seen == {entry.id for entry in RULES}


def test_misestimate_names_the_table_from_an_ancestor(
    load_example: Callable[[str], Plan]
) -> None:
    plan = load_example("bitmap_recheck.txt")
    index_scan = plan.root.children[1].children[0]
    assert index_scan.node_type == "Bitmap Index Scan"
    assert index_scan.relation is None
    diagnosis = spatial_row_misestimate(index_scan, Context(plan=plan))
    assert diagnosis is not None
    assert "ANALYZE roads;" in diagnosis.suggestion
