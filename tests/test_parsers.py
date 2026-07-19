"""Tests for the JSON and text EXPLAIN parsers, and format detection."""

from __future__ import annotations

import json
from typing import Callable

import pytest

from spatial_explain import Plan, PlanParseError, detect_format, parse_plan
from spatial_explain.parsers import json_plan, text_plan

MINIMAL_JSON = """
[{"Plan": {"Node Type": "Seq Scan", "Relation Name": "roads", "Alias": "r",
           "Plan Rows": 12, "Plan Width": 40, "Total Cost": 8.5}}]
"""

TEXT_WITH_BUFFERS = """
 Bitmap Heap Scan on parcels p  (cost=4.32..85.21 rows=21 width=124) (actual time=0.512..12.334 rows=18 loops=1)
   Recheck Cond: (p.geom && '0101'::geometry)
   Filter: st_intersects(p.geom, '0101'::geometry)
   Rows Removed by Filter: 3
   Rows Removed by Index Recheck: 9
   Heap Blocks: exact=12 lossy=4
   Buffers: shared hit=40 read=3 dirtied=1, temp read=2 written=5
   ->  Bitmap Index Scan on parcels_geom_idx  (cost=0.00..4.31 rows=21 width=0) (actual time=0.301..0.301 rows=21 loops=1)
         Index Cond: (p.geom && '0101'::geometry)
         Buffers: shared hit=4
 Planning Time: 0.240 ms
 Execution Time: 12.500 ms
"""


# --- JSON ------------------------------------------------------------------


def test_json_parses_scalar_and_nested_fields(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("healthy_dwithin.json")
    assert plan.source_format == "json"
    scan = plan.root
    assert scan.node_type == "Bitmap Heap Scan"
    assert scan.relation == "sensors"
    assert scan.filter is not None and "st_dwithin" in scan.filter
    assert scan.rows_removed_by_filter == 18
    assert scan.heap_blocks_exact == 66
    assert scan.buffers.shared_hit == 68
    index_scan = scan.children[0]
    assert index_scan.index_name == "sensors_geom_idx"
    assert index_scan.index_cond is not None and "&&" in index_scan.index_cond
    assert plan.planning_time == pytest.approx(5.95)
    assert plan.execution_time == pytest.approx(0.4)


def test_json_reads_postgres_heap_block_key_names(load_example: Callable[[str], Plan]) -> None:
    """PostgreSQL writes 'Exact Heap Blocks', not 'Heap Blocks Exact'."""
    plan = load_example("cold_index_scan.json")
    scan = plan.root.children[0]
    assert scan.node_type == "Bitmap Heap Scan"
    assert scan.heap_blocks_exact == 33334
    assert scan.heap_blocks_lossy == 0


def test_json_reads_parallel_aware_flag(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("missing_gist_index.json")
    scan = plan.root.children[0]
    assert scan.parallel_aware is True
    assert plan.root.parallel_aware is False


def test_json_sort_key_becomes_order_by(load_example: Callable[[str], Plan]) -> None:
    plan = load_example("knn_sort.json")
    sort = plan.root.children[0].children[0]
    assert sort.sort_key and "<->" in sort.sort_key[0]
    assert sort.order_by == sort.sort_key[0]


def test_json_accepts_bare_plan_object() -> None:
    document = json.loads(MINIMAL_JSON)[0]
    plan = json_plan.parse_document(document)
    assert plan.root.relation == "roads"
    assert plan.analyzed is False


def test_json_accepts_driver_wrapped_document() -> None:
    document = {"QUERY PLAN": json.loads(MINIMAL_JSON)}
    plan = json_plan.parse_document(document)
    assert plan.root.node_type == "Seq Scan"


def test_json_collects_trigger_names() -> None:
    document = json.loads(MINIMAL_JSON)
    document[0]["Triggers"] = [{"Trigger Name": "audit_parcels"}, "junk"]
    plan = json_plan.parse_document(document)
    assert plan.triggers == ("audit_parcels",)


def test_json_order_by_list_is_joined() -> None:
    document = json.loads(MINIMAL_JSON)
    document[0]["Plan"]["Order By"] = ["(geom <-> a)", "(id)"]
    plan = json_plan.parse_document(document)
    assert plan.root.order_by == "(geom <-> a), (id)"


def test_json_ignores_non_numeric_values_for_numeric_fields() -> None:
    document = json.loads(MINIMAL_JSON)
    document[0]["Plan"]["Actual Rows"] = "not-a-number"
    plan = json_plan.parse_document(document)
    assert plan.root.actual_rows is None


@pytest.mark.parametrize(
    "payload, message",
    [
        ("{not json", "not valid JSON"),
        ("[]", "empty"),
        ('{"foo": 1}', "could not locate"),
        ('[{"Plan": 3}]', "no 'Plan' key"),
        ('[{"Plan": {"Relation Name": "x"}}]', "Node Type"),
    ],
)
def test_json_errors_are_specific(payload: str, message: str) -> None:
    with pytest.raises(PlanParseError, match=message):
        json_plan.parse(payload)


# --- text ------------------------------------------------------------------


def test_text_parses_tree_conditions_and_buffers() -> None:
    plan = text_plan.parse(TEXT_WITH_BUFFERS)
    root = plan.root
    assert root.node_type == "Bitmap Heap Scan"
    assert root.relation == "parcels"
    assert root.alias == "p"
    assert root.startup_cost == pytest.approx(4.32)
    assert root.total_cost == pytest.approx(85.21)
    assert root.plan_rows == 21
    assert root.actual_rows == 18
    assert root.actual_loops == 1
    assert root.actual_total_time == pytest.approx(12.334)
    assert root.rows_removed_by_filter == 3
    assert root.rows_removed_by_index_recheck == 9
    assert root.heap_blocks_exact == 12
    assert root.heap_blocks_lossy == 4
    assert root.buffers.shared_hit == 40
    assert root.buffers.shared_read == 3
    assert root.buffers.shared_dirtied == 1
    assert root.buffers.temp_read == 2
    assert root.buffers.temp_written == 5
    assert plan.planning_time == pytest.approx(0.240)
    assert plan.execution_time == pytest.approx(12.5)

    child = root.children[0]
    assert child.node_type == "Bitmap Index Scan"
    assert child.index_name == "parcels_geom_idx"
    assert child.relation is None
    assert child.depth == 1


def test_text_builds_a_multi_level_tree(examples_dir) -> None:
    plan = text_plan.parse((examples_dir / "distance_join.txt").read_text())
    assert plan.root.node_type == "Nested Loop"
    assert [child.node_type for child in plan.root.children] == [
        "Bitmap Heap Scan",
        "Materialize",
    ]
    parcels = plan.root.children[1].children[0]
    assert parcels.relation == "parcels_noidx"
    assert parcels.depth == 2
    assert parcels.actual_loops == 1
    assert plan.root.rows_removed_by_join_filter == 26661278


def test_text_ignores_psql_decoration(examples_dir) -> None:
    plan = text_plan.parse((examples_dir / "bitmap_recheck.txt").read_text())
    assert len(plan.nodes()) == 4
    assert plan.root.node_type == "Nested Loop"


def test_text_keeps_the_planning_block_out_of_the_last_node(examples_dir) -> None:
    """The trailing 'Planning:' section carries its own Buffers line."""
    plan = text_plan.parse((examples_dir / "bitmap_recheck.txt").read_text())
    bitmap_index_scan = plan.nodes()[-1]
    assert bitmap_index_scan.node_type == "Bitmap Index Scan"
    assert bitmap_index_scan.buffers.shared_hit == 19  # not the 240 of the Planning block


def test_text_handles_never_executed_nodes() -> None:
    plan = text_plan.parse(
        " Nested Loop  (cost=0.00..1.00 rows=1 width=4) (actual time=0.1..0.2 rows=1 loops=1)\n"
        "   ->  Seq Scan on t  (cost=0.00..1.00 rows=1 width=4) (never executed)\n"
    )
    child = plan.root.children[0]
    assert child.actual_rows == 0
    assert child.actual_loops == 0
    assert child.total_actual_rows == 0


def test_text_handles_timing_off() -> None:
    plan = text_plan.parse(
        " Seq Scan on t  (cost=0.00..1.00 rows=7 width=4) (actual rows=9 loops=1)\n"
    )
    assert plan.root.actual_rows == 9
    assert plan.root.actual_total_time is None
    assert plan.analyzed is False


def test_text_marks_parallel_nodes() -> None:
    plan = text_plan.parse(
        " Gather  (cost=0.00..2.00 rows=1 width=4) (actual time=0.1..9.0 rows=3 loops=1)\n"
        "   ->  Parallel Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)"
        " (actual time=0.1..8.0 rows=1 loops=3)\n"
    )
    assert plan.root.children[0].parallel_aware is True


def test_text_reads_sort_key_and_trigger() -> None:
    plan = text_plan.parse(
        " Sort  (cost=0.00..1.00 rows=1 width=4) (actual time=0.1..0.2 rows=1 loops=1)\n"
        "   Sort Key: ((s.geom <-> '0101'::geometry)), s.id\n"
        " Trigger audit_row: time=1.5 calls=3\n"
    )
    assert plan.root.sort_key == ("((s.geom <-> '0101'::geometry))", "s.id")
    assert plan.root.order_by is not None
    assert plan.triggers == ("audit_row",)


def test_text_unquotes_mixed_case_identifiers() -> None:
    plan = text_plan.parse(
        ' Index Scan using "Roads_Geom_idx" on "Roads" r  (cost=0.00..1.00 rows=1 width=4)\n'
    )
    assert plan.root.index_name == "Roads_Geom_idx"
    assert plan.root.relation == "Roads"
    assert plan.root.alias == "r"


def test_text_ignores_unrecognized_detail_lines() -> None:
    plan = text_plan.parse(
        " Sort  (cost=0.00..1.00 rows=1 width=4) (actual time=0.1..0.2 rows=1 loops=1)\n"
        "   Sort Method: quicksort  Memory: 25kB\n"
        "   Rows Removed by Filter: not-a-number\n"
        "   no colon here\n"
    )
    assert plan.root.rows_removed_by_filter is None


def test_text_rejects_input_without_nodes() -> None:
    with pytest.raises(PlanParseError, match="no plan nodes found"):
        text_plan.parse("QUERY PLAN\n----------\n(0 rows)\n")


# --- detection and dispatch -------------------------------------------------


@pytest.mark.parametrize(
    "payload, expected",
    [("  [{}]", "json"), ("{}", "json"), (" Seq Scan on t", "text")],
)
def test_detect_format(payload: str, expected: str) -> None:
    assert detect_format(payload) == expected


def test_detect_format_rejects_empty_input() -> None:
    with pytest.raises(PlanParseError, match="empty"):
        detect_format("   ")


def test_parse_plan_dispatches_on_content() -> None:
    assert parse_plan(MINIMAL_JSON).source_format == "json"
    assert parse_plan(TEXT_WITH_BUFFERS).source_format == "text"


def test_parse_plan_honours_explicit_format() -> None:
    assert parse_plan(MINIMAL_JSON, "json").source_format == "json"
    with pytest.raises(PlanParseError, match="no plan nodes found"):
        parse_plan(MINIMAL_JSON, "text")


def test_parse_plan_falls_back_when_detection_is_wrong() -> None:
    # A text plan whose first character makes it look like JSON.
    payload = "{a plan follows}\n Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)\n"
    assert parse_plan(payload).root.relation == "t"


def test_parse_plan_rejects_empty_and_unknown_format() -> None:
    with pytest.raises(PlanParseError, match="empty"):
        parse_plan("\n\n")
    with pytest.raises(PlanParseError, match="unknown plan format"):
        parse_plan(MINIMAL_JSON, "yaml")
