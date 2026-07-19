"""The spatial rule engine.

Each rule is a small, independently testable function that looks at exactly one
plan node and returns either ``None`` or a
:class:`~spatial_explain.findings.Diagnosis`. Rule metadata — id, title, default
severity and documentation link — lives on the :class:`Rule` wrapper, so a rule
body only has to describe what it saw and what to do about it.

Rules register themselves with the :func:`rule` decorator and are collected in
:data:`RULES`, in the order they appear in this module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from . import spatial
from .findings import Diagnosis, Finding, Report, Severity
from .model import Plan, PlanNode

DOCS_CORE_PATTERNS = "https://www.postgis-python.com/mastering-core-spatial-query-patterns/"
DOCS_GIST_INDEXING = "https://www.postgis-python.com/advanced-gist-indexing-optimization/"
DOCS_MONITORING = "https://www.postgis-python.com/spatial-performance-monitoring-and-observability/"
DOCS_MIGRATIONS = "https://www.postgis-python.com/spatial-schema-migrations-and-evolution/"

#: Node types that read a whole relation without an index.
SEQUENTIAL_SCANS: frozenset[str] = frozenset({"Seq Scan", "Parallel Seq Scan"})

#: Node types that read heap tuples and can therefore carry a residual filter.
SCAN_NODES: frozenset[str] = frozenset(
    {
        "Seq Scan",
        "Parallel Seq Scan",
        "Index Scan",
        "Parallel Index Scan",
        "Index Only Scan",
        "Parallel Index Only Scan",
        "Bitmap Heap Scan",
        "Parallel Bitmap Heap Scan",
        "Tid Scan",
        "Foreign Scan",
    }
)

#: Transform-family functions worth flagging when wrapped around a column.
INDEX_DEFEATING_FUNCTIONS: frozenset[str] = spatial.TRANSFORMING_FUNCTIONS - {
    "st_collect",
    "st_union",
}


@dataclass(frozen=True)
class Thresholds:
    """Tunable cut-offs shared by the rules.

    Defaults are deliberately conservative so that a healthy plan produces no
    output at all; lower them when auditing, raise them when gating CI.
    """

    #: Actual/estimated row ratio above which a row estimate is "wrong".
    misestimation_factor: float = 10.0
    #: Minimum row count before a misestimate is worth reporting.
    misestimation_min_rows: float = 100.0
    #: Fraction of candidate rows discarded after the index before complaining.
    recheck_ratio: float = 0.25
    #: Minimum discarded rows before a loose-prefilter finding is worth raising.
    recheck_min_rows: float = 100.0
    #: Outer-side row count that makes a spatial nested loop expensive.
    nested_loop_rows: float = 1000.0
    #: Fraction of shared-buffer accesses that must be reads to count as cold.
    shared_read_ratio: float = 0.5
    #: Minimum blocks read from disk before cache behaviour is worth reporting.
    shared_read_min_blocks: int = 1000
    #: Rows a residual function filter must discard before suggesting an index.
    function_filter_min_rows: float = 1000.0


@dataclass
class Context:
    """Everything a rule may consult besides the node it was handed."""

    plan: Plan
    thresholds: Thresholds = field(default_factory=Thresholds)


RuleFunction = Callable[[PlanNode, Context], Optional[Diagnosis]]


@dataclass(frozen=True)
class Rule:
    """A registered diagnostic: metadata plus the check that produces it."""

    id: str
    title: str
    severity: Severity
    check: RuleFunction
    docs_url: Optional[str] = None

    def apply(self, node: PlanNode, context: Context) -> Optional[Finding]:
        """Run the check and, if it fires, build the finding for ``node``."""
        diagnosis = self.check(node, context)
        if diagnosis is None:
            return None
        return Finding(
            id=self.id,
            severity=diagnosis.severity or self.severity,
            title=self.title,
            explanation=diagnosis.explanation,
            suggestion=diagnosis.suggestion,
            node_path=node.path,
            node_type=node.node_type,
            relation=node.relation,
            evidence=diagnosis.evidence,
            ddl=diagnosis.ddl,
            docs_url=self.docs_url,
        )


RULES: list[Rule] = []


def rule(
    *, id: str, title: str, severity: Severity, docs_url: Optional[str] = None
) -> Callable[[RuleFunction], RuleFunction]:
    """Register a rule check under the given metadata.

    The decorated function is returned unchanged so it stays directly callable
    from tests.
    """

    def decorate(check: RuleFunction) -> RuleFunction:
        RULES.append(Rule(id=id, title=title, severity=severity, check=check, docs_url=docs_url))
        return check

    return decorate


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _index_name_for(relation: str, column: str) -> str:
    """Conventional index name, matching what ``CREATE INDEX`` would generate."""
    return f"{relation}_{column}_idx"


def _gist_ddl(relation: str, column: str) -> str:
    """The GiST index DDL to recommend for ``relation(column)``."""
    return (
        f"CREATE INDEX CONCURRENTLY {_index_name_for(relation, column)}\n"
        f"    ON {relation} USING GIST ({column});"
    )


def _spatial_conditions(node: PlanNode) -> dict[str, str]:
    """The node's conditions that mention geometry or geography."""
    return {
        kind: expression
        for kind, expression in node.conditions().items()
        if spatial.is_spatial_expression(expression)
    }


def _exclusive_shared_read(node: PlanNode) -> int:
    """Blocks read from disk by this node alone, with children subtracted."""
    child_reads = sum(child.buffers.shared_read for child in node.children)
    return max(node.buffers.shared_read - child_reads, 0)


def _exclusive_shared_hit(node: PlanNode) -> int:
    """Blocks found in cache by this node alone, with children subtracted."""
    child_hits = sum(child.buffers.shared_hit for child in node.children)
    return max(node.buffers.shared_hit - child_hits, 0)


def _estimates_from_selectivity(node: PlanNode) -> bool:
    """True for nodes whose row estimate comes from predicate selectivity."""
    if node.node_type in SCAN_NODES or "Bitmap Index Scan" in node.node_type:
        return True
    return node.node_type.startswith(("Nested Loop", "Hash Join", "Merge Join"))


def _wraps_a_column(expression: Optional[str]) -> bool:
    """True when an index-defeating function is applied to a column reference."""
    return any(
        call.arguments and spatial.is_column_reference(call.arguments[0])
        for call in spatial.find_calls(expression, INDEX_DEFEATING_FUNCTIONS)
    )


def _nearest_relation(node: PlanNode) -> Optional[str]:
    """The relation this node reads, looking at its ancestors then its children.

    Bitmap Index Scan nodes name only the index, so the table has to come from
    the Bitmap Heap Scan above them.
    """
    ancestor: Optional[PlanNode] = node
    while ancestor is not None:
        if ancestor.relation:
            return ancestor.relation
        ancestor = ancestor.parent
    return next((child.relation for child in node.descendants() if child.relation), None)


def _outer_child(node: PlanNode) -> Optional[PlanNode]:
    """The driving (first) input of a join node."""
    return node.children[0] if node.children else None


def _driven_by_spatial_index(node: PlanNode) -> bool:
    """True when a bitmap heap scan's candidate rows came from a spatial index.

    The bitmap can be built from several indexes combined by BitmapAnd/BitmapOr,
    so the whole subtree is searched, not just the immediate child.
    """
    if spatial.is_spatial_expression(node.recheck_cond):
        return True
    return any(
        "Bitmap Index Scan" in child.node_type and spatial.is_spatial_expression(child.index_cond)
        for child in node.descendants()
    )


def _has_bbox_prefilter_below(node: PlanNode) -> bool:
    """True when any node beneath ``node`` carries a bounding-box index test.

    BitmapAnd/BitmapOr sit between a Bitmap Heap Scan and the Bitmap Index Scan
    that holds the ``&&``, so the search cannot stop at the direct children.
    """
    return any(
        spatial.has_bbox_prefilter(child.index_cond)
        or spatial.has_bbox_prefilter(child.recheck_cond)
        for child in node.descendants()
    )


def _inner_index_conditions(node: PlanNode) -> list[Optional[str]]:
    """Index conditions on a join's inner side, however deeply they are nested.

    When the inner side is a bitmap scan the correlated condition sits on the
    Bitmap Index Scan, two levels below the join. Only ``Index Cond`` and
    ``Recheck Cond`` are collected: those are re-evaluated per outer row and so
    express the join, whereas a ``Filter`` may be an unrelated local predicate.
    """
    conditions: list[Optional[str]] = []
    for inner in node.children[1:]:
        for candidate in inner.walk():
            conditions.append(candidate.index_cond)
            conditions.append(candidate.recheck_cond)
    return conditions


def _limited_from_above(node: PlanNode) -> bool:
    """True when an ancestor Limit can stop this node before it runs to completion.

    PostgreSQL estimates rows for a full execution, so a node cut short by a
    LIMIT looks like a huge over-estimate even when the estimate was right.
    """
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.node_type == "Limit":
            return True
        ancestor = ancestor.parent
    return False


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


@rule(
    id="missing-gist-index",
    title="Sequential scan with a spatial predicate: no usable GiST index",
    severity=Severity.CRITICAL,
    docs_url=DOCS_GIST_INDEXING,
)
def missing_gist_index(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag a Seq Scan whose filter is an indexable PostGIS predicate."""
    if node.node_type not in SEQUENTIAL_SCANS:
        return None
    predicates = spatial.index_assisted_predicates(node.filter)
    has_box = spatial.has_bbox_prefilter(node.filter)
    if not predicates and not has_box:
        return None
    if _wraps_a_column(node.filter):
        # The column is behind a function call, so plain GiST DDL would not help
        # here; transform-defeats-index reports the actual cause.
        return None

    evidence: dict[str, object] = {
        "filter": node.filter,
        "predicates": sorted(predicates) or ["&&"],
        "estimated_rows": node.plan_rows * (node.actual_loops or 1),
    }
    if node.total_actual_rows is not None:
        evidence["rows_returned"] = node.total_actual_rows
    if node.rows_removed_by_filter is not None:
        evidence["rows_removed_by_filter"] = node.rows_removed_by_filter * (node.actual_loops or 1)
    if node.exclusive_time is not None:
        evidence["exclusive_time_ms"] = round(node.exclusive_time, 3)
    if not node.buffers.is_empty():
        evidence["shared_blocks"] = node.buffers.total_shared

    column = spatial.guess_geometry_column(node.filter, node.alias or node.relation)
    ddl = _gist_ddl(node.relation, column) if node.relation and column else None
    if ddl:
        suggestion = (
            f"Build a GiST index on {node.relation}.{column} so the predicate can be answered "
            "from the index instead of by reading every row."
        )
    else:
        suggestion = (
            "Build a GiST index on the geometry column this predicate reads. The column name "
            "could not be inferred from the plan, so check the query text before running DDL."
        )

    return Diagnosis(
        explanation=(
            f"{node.label} evaluates {', '.join(sorted(predicates)) or 'a bounding-box operator'} "
            "row by row. PostGIS can answer this predicate from a GiST index, but the planner had "
            "no index available and fell back to reading the whole table."
        ),
        suggestion=suggestion,
        evidence=evidence,
        ddl=ddl,
    )


@rule(
    id="spatial-row-misestimate",
    title="Row estimate on a spatial node is far from reality",
    severity=Severity.WARNING,
    docs_url=DOCS_MONITORING,
)
def spatial_row_misestimate(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag spatial nodes where the planner's row estimate is badly wrong."""
    if not _estimates_from_selectivity(node):
        # Sort, Limit, Aggregate and friends inherit their estimate from below,
        # so a mismatch there is a symptom, not a cause.
        return None
    conditions = _spatial_conditions(node)
    if not conditions:
        return None
    factor = node.misestimation_factor
    actual = node.total_actual_rows
    if factor is None or actual is None:
        return None
    estimated = node.plan_rows * (node.actual_loops or 1)
    if factor < context.thresholds.misestimation_factor:
        return None
    if max(actual, estimated) < context.thresholds.misestimation_min_rows:
        return None

    direction = node.estimate_direction
    if direction == "over" and _limited_from_above(node):
        # A LIMIT stopped the scan early. The estimate describes a full run, so
        # the gap is the LIMIT doing its job, not a bad spatial histogram.
        return None
    consequence = (
        "Under-estimates push the planner towards nested loops and un-hashed joins that fall "
        "apart at the real row count."
        if direction == "under"
        else "Over-estimates push the planner away from index scans it should have used."
    )
    relation = _nearest_relation(node) or "<table>"
    return Diagnosis(
        explanation=(
            f"{node.label} was estimated at {estimated:,.0f} rows but returned {actual:,.0f} "
            f"({factor:,.0f}x {direction}-estimate). PostGIS selectivity for the "
            f"{', '.join(sorted(spatial.functions_in(' '.join(conditions.values())))) or 'spatial'} "
            f"predicate is derived from the geometry column's statistics. {consequence}"
        ),
        suggestion=(
            f"Run ANALYZE {relation}; if the estimate stays wrong, raise the statistics target on "
            f"the geometry column (ALTER TABLE {relation} ALTER COLUMN <geom> SET STATISTICS 1000) "
            "and re-analyze. The spatial histogram is what drives this estimate."
        ),
        evidence={
            "estimated_rows": estimated,
            "actual_rows": actual,
            "factor": round(factor, 1),
            "direction": direction,
            "conditions": conditions,
        },
    )


@rule(
    id="st-distance-not-sargable",
    title="ST_Distance comparison used instead of ST_DWithin",
    severity=Severity.CRITICAL,
    docs_url=DOCS_CORE_PATTERNS,
)
def st_distance_not_sargable(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag ``ST_Distance(a, b) < x``, which no index can satisfy."""
    for kind, expression in node.conditions().items():
        comparisons = spatial.distance_comparisons(expression)
        if not comparisons:
            continue
        call, operator, bound = comparisons[0]
        arguments = list(call.arguments)
        rewrite = (
            f"ST_DWithin({arguments[0]}, {arguments[1]}, {bound})"
            if len(arguments) >= 2
            else "ST_DWithin(<geom_a>, <geom_b>, <distance>)"
        )
        evidence: dict[str, object] = {
            "condition_kind": kind,
            "expression": expression,
            "comparison": f"{call.text} {operator} {bound}",
            "rewrite": rewrite,
        }
        if node.total_actual_rows is not None:
            evidence["rows_returned"] = node.total_actual_rows
        if node.rows_removed_by_filter is not None:
            evidence["rows_removed_by_filter"] = node.rows_removed_by_filter * (
                node.actual_loops or 1
            )
        return Diagnosis(
            explanation=(
                f"The {kind.lower()} on {node.label} compares {call.name} against a "
                "constant. That is a function result, not an indexable operator, so every "
                "candidate row must be measured before it can be discarded. ST_DWithin expresses "
                "the same test as a bounding-box expansion the GiST index can answer directly."
            ),
            suggestion=f"Rewrite the predicate as {rewrite}.",
            evidence=evidence,
        )
    return None


@rule(
    id="loose-bbox-prefilter",
    title="Bitmap heap scan discards most of what the index returned",
    severity=Severity.WARNING,
    docs_url=DOCS_GIST_INDEXING,
)
def loose_bbox_prefilter(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag bitmap scans where the exact predicate throws away most candidates."""
    if "Bitmap Heap Scan" not in node.node_type:
        return None
    if not _driven_by_spatial_index(node):
        # The discarded rows came from a non-spatial index (a btree on some
        # attribute), so the box-versus-geometry gap this rule describes is not
        # what threw them away.
        return None
    if not spatial.is_spatial_expression(node.recheck_cond) and not spatial.is_spatial_expression(
        node.filter
    ):
        return None

    loops = node.actual_loops or 1
    recheck_removed = (node.rows_removed_by_index_recheck or 0.0) * loops
    filter_removed = (node.rows_removed_by_filter or 0.0) * loops
    removed = recheck_removed + filter_removed
    kept = node.total_actual_rows or 0.0
    candidates = removed + kept
    if candidates <= 0 or removed < context.thresholds.recheck_min_rows:
        return None
    ratio = removed / candidates
    if ratio < context.thresholds.recheck_ratio:
        return None

    return Diagnosis(
        explanation=(
            f"The index handed {candidates:,.0f} candidate rows to {node.label} and "
            f"{removed:,.0f} of them ({ratio:.0%}) were discarded by the exact predicate. The "
            "bounding boxes of these geometries overlap the search area but the geometries "
            "themselves do not, so the heap fetch and the exact test are doing the real work."
        ),
        suggestion=(
            "Reduce the box/geometry gap: index simplified or subdivided geometry "
            "(ST_Subdivide on large polygons is the usual fix), or add a selective non-spatial "
            "column to the WHERE clause so fewer candidates reach the recheck. Confirm the "
            "improvement with EXPLAIN (ANALYZE, BUFFERS)."
        ),
        evidence={
            "candidate_rows": candidates,
            "rows_kept": kept,
            "rows_removed_by_index_recheck": recheck_removed,
            "rows_removed_by_filter": filter_removed,
            "discard_ratio": round(ratio, 3),
            "recheck_cond": node.recheck_cond,
            "filter": node.filter,
            "heap_blocks_lossy": node.heap_blocks_lossy,
        },
    )


@rule(
    id="missing-bbox-operator",
    title="Exact spatial predicate with no bounding-box prefilter",
    severity=Severity.WARNING,
    docs_url=DOCS_CORE_PATTERNS,
)
def missing_bbox_operator(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag an exact predicate evaluated without any ``&&`` box test."""
    if node.node_type in SEQUENTIAL_SCANS:
        # Covered in more actionable detail by missing-gist-index.
        return None
    conditions = node.conditions()
    if not conditions:
        return None
    predicates: set[str] = set()
    for expression in conditions.values():
        predicates |= spatial.index_assisted_predicates(expression)
    predicates -= {"st_dwithin", "st_dfullywithin", "st_3ddwithin"}
    if not predicates:
        return None
    if any(spatial.has_bbox_prefilter(expression) for expression in conditions.values()):
        return None
    if _has_bbox_prefilter_below(node):
        return None

    names = ", ".join(sorted(predicates))
    return Diagnosis(
        explanation=(
            f"{node.label} evaluates {names} with no && bounding-box operator anywhere in the "
            "plan. PostGIS normally rewrites these predicates into an index-backed box test plus "
            "an exact recheck; when the rewrite does not happen — a mismatched SRID, a geography "
            "cast, a wrapping function, or a predicate hidden inside an OR — the exact test runs "
            "against every candidate row."
        ),
        suggestion=(
            "Check that both arguments are the same type and SRID, and that the geometry column "
            "is referenced directly. Adding an explicit `a.geom && b.geom` alongside the exact "
            "predicate makes the box test visible in the plan and forces the index consideration."
        ),
        evidence={
            "predicates": sorted(predicates),
            "conditions": conditions,
        },
    )


@rule(
    id="knn-without-index",
    title="KNN ordering resolved by a sort instead of an index scan",
    severity=Severity.WARNING,
    docs_url=DOCS_CORE_PATTERNS,
)
def knn_without_index(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag ``ORDER BY geom <-> ...`` that materializes and sorts everything."""
    if "Sort" not in node.node_type:
        return None
    keys = " ".join(node.sort_key) if node.sort_key else (node.order_by or "")
    if not spatial.has_knn_operator(keys):
        return None
    if any(spatial.has_knn_operator(child.order_by) for child in node.descendants()):
        return None

    evidence: dict[str, object] = {"sort_key": keys}
    if node.total_actual_rows is not None:
        evidence["rows_sorted"] = node.total_actual_rows
    if node.exclusive_time is not None:
        evidence["sort_time_ms"] = round(node.exclusive_time, 3)
    source = next(
        (child for child in node.descendants() if child.relation),
        None,
    )
    ddl = None
    if source is not None and source.relation:
        column = spatial.guess_geometry_column(keys, source.alias or source.relation)
        if column:
            ddl = _gist_ddl(source.relation, column)
            evidence["source_relation"] = source.relation

    return Diagnosis(
        explanation=(
            "The distance operator appears in a Sort node, so every candidate row was read, "
            "measured and sorted before LIMIT could discard almost all of it. A GiST index on "
            "the geometry column supports the <-> operator directly and lets the executor walk "
            "the index in distance order, stopping after the requested number of rows."
        ),
        suggestion=(
            "Make sure a GiST index exists on the ordered geometry column, that ORDER BY names "
            "that column directly (no ST_Transform or cast around it), and that the other operand "
            "is a constant or parameter. Index-assisted KNN also requires the ORDER BY to be the "
            "only ordering term."
        ),
        evidence=evidence,
        ddl=ddl,
    )


@rule(
    id="spatial-nested-loop",
    title="Spatial join executed as a nested loop over a large outer side",
    severity=Severity.WARNING,
    docs_url=DOCS_CORE_PATTERNS,
)
def spatial_nested_loop(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag nested-loop spatial joins whose driving side is large."""
    if not node.node_type.startswith("Nested Loop"):
        return None
    inner_conditions = _inner_index_conditions(node)
    expressions = [node.join_filter, *inner_conditions]
    if not any(spatial.is_spatial_expression(expression) for expression in expressions):
        return None

    outer = _outer_child(node)
    if outer is None:
        return None
    outer_rows = outer.total_actual_rows
    if outer_rows is None:
        outer_rows = outer.plan_rows
    if outer_rows < context.thresholds.nested_loop_rows:
        return None

    evidence: dict[str, object] = {
        "outer_node": outer.label,
        "outer_rows": outer_rows,
        "join_filter": node.join_filter,
        "inner_index_cond": next((cond for cond in inner_conditions if cond), None),
    }
    if node.total_actual_time is not None:
        evidence["join_time_ms"] = round(node.total_actual_time, 3)
    if node.rows_removed_by_join_filter is not None:
        evidence["rows_removed_by_join_filter"] = node.rows_removed_by_join_filter * (
            node.actual_loops or 1
        )

    return Diagnosis(
        explanation=(
            f"The join drives {outer_rows:,.0f} outer rows into the inner side, re-executing it "
            "once per row. Nested loops are the right shape for a selective spatial join, but at "
            "this outer row count the per-loop cost dominates and any inefficiency on the inner "
            "side is multiplied by the outer count."
        ),
        suggestion=(
            "Reduce the outer side first (push the non-spatial filters down), and make sure the "
            "inner side is an index scan on a GiST index rather than a re-scanned sequential "
            "scan. For genuinely large joins, chunk the outer relation or materialize a coarser "
            "join key (a grid cell or ST_Subdivide'd geometry) so the box test is cheaper."
        ),
        evidence=evidence,
    )


@rule(
    id="cold-cache-reads",
    title="Node reads most of its blocks from disk rather than cache",
    severity=Severity.INFO,
    docs_url=DOCS_MONITORING,
)
def cold_cache_reads(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag nodes dominated by ``shared read`` instead of ``shared hit``."""
    reads = _exclusive_shared_read(node)
    hits = _exclusive_shared_hit(node)
    total = reads + hits
    if total == 0 or reads < context.thresholds.shared_read_min_blocks:
        return None
    ratio = reads / total
    if ratio < context.thresholds.shared_read_ratio:
        return None

    return Diagnosis(
        explanation=(
            f"{node.label} read {reads:,} blocks ({reads * 8 / 1024:,.1f} MB) from outside the "
            f"buffer cache against {hits:,} cache hits, {ratio:.0%} misses. Either this data is "
            "genuinely cold, or the object is larger than it needs to be — a bloated GiST index "
            "keeps paying this cost on every execution."
        ),
        suggestion=(
            "Compare the object size against its live tuple count (pgstattuple, or "
            "pg_relation_size versus reltuples). If a GiST index is bloated, REINDEX INDEX "
            "CONCURRENTLY rebuilds it without blocking writes. If the data is simply cold, this "
            "is expected on the first execution and should disappear on a warm run."
        ),
        evidence={
            "shared_read_blocks": reads,
            "shared_hit_blocks": hits,
            "read_ratio": round(ratio, 3),
            "approx_megabytes": round(reads * 8 / 1024, 2),
        },
        severity=Severity.WARNING if ratio >= 0.9 else Severity.INFO,
    )


@rule(
    id="function-filter-on-geometry",
    title="Residual function filter on geometry could be indexed",
    severity=Severity.INFO,
    docs_url=DOCS_GIST_INDEXING,
)
def function_filter_on_geometry(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag ``ST_Area(geom) > x``-style filters that a functional index covers."""
    if node.node_type not in SCAN_NODES or not node.filter:
        return None
    candidates = [
        call
        for call in spatial.find_calls(node.filter, spatial.functions_in(node.filter))
        if call.name not in spatial.INDEX_ASSISTED_PREDICATES
        and not call.name.startswith("st_distance")
        and call.name not in INDEX_DEFEATING_FUNCTIONS
        and call.arguments
        and spatial.is_column_reference(call.arguments[0])
    ]
    if not candidates:
        return None
    loops = node.actual_loops or 1
    removed = (node.rows_removed_by_filter or 0.0) * loops
    if node.actual_rows is not None and removed < context.thresholds.function_filter_min_rows:
        return None

    call = candidates[0]
    column = call.arguments[0].split(".")[-1]
    relation = node.relation
    ddl = (
        f"CREATE INDEX CONCURRENTLY {relation}_{call.name}_{column}_idx\n"
        f"    ON {relation} (({call.name}({column})));"
        if relation
        else None
    )
    return Diagnosis(
        explanation=(
            f"{node.label} evaluates {call.name} on every row it reads and discards "
            f"{removed:,.0f} of them afterwards. The function is deterministic on the geometry "
            "column, so its result can be indexed instead of recomputed."
        ),
        suggestion=(
            "Add an expression index on the function result, or — if the filter always selects "
            "the same slice of the table — a partial index with the predicate in its WHERE "
            "clause, which is smaller and cheaper to maintain."
        ),
        evidence={
            "filter": node.filter,
            "function": call.name,
            "rows_removed_by_filter": removed,
            "rows_returned": node.total_actual_rows,
        },
        ddl=ddl,
    )


@rule(
    id="transform-defeats-index",
    title="Geometry-transforming function wraps the indexed column",
    severity=Severity.WARNING,
    docs_url=DOCS_MIGRATIONS,
)
def transform_defeats_index(node: PlanNode, context: Context) -> Optional[Diagnosis]:
    """Flag ``ST_Transform(t.geom, ...)`` inside a predicate."""
    for kind, expression in node.conditions().items():
        for call in spatial.find_calls(expression, INDEX_DEFEATING_FUNCTIONS):
            if not call.arguments or not spatial.is_column_reference(call.arguments[0]):
                continue
            column = call.arguments[0]
            target_srid = call.arguments[1] if len(call.arguments) > 1 else None
            relation = node.relation
            ddl = None
            if relation and call.name == "st_transform" and target_srid:
                ddl = (
                    f"CREATE INDEX CONCURRENTLY {relation}_geom_{target_srid}_idx\n"
                    f"    ON {relation} USING GIST (ST_Transform({column.split('.')[-1]}, "
                    f"{target_srid}));"
                )
            return Diagnosis(
                explanation=(
                    f"The {kind.lower()} applies {call.name} to {column}. A GiST index "
                    "stores the bounding boxes of the stored values, so once the column is passed "
                    "through a function the index no longer describes what is being compared and "
                    "the planner cannot use it."
                ),
                suggestion=(
                    "Transform the constant side into the column's SRID instead of transforming "
                    "the column, so the index stays usable. Where the query genuinely needs the "
                    "other SRID on every row, add an expression index on the transformed value, "
                    "or store a second, permanently-transformed geometry column and index that."
                ),
                evidence={
                    "condition_kind": kind,
                    "expression": expression,
                    "function": call.name,
                    "column": column,
                    "target_srid": target_srid,
                },
                ddl=ddl,
            )
    return None


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def analyze(
    plan: Plan,
    thresholds: Optional[Thresholds] = None,
    rules: Optional[list[Rule]] = None,
    disabled: Optional[set[str]] = None,
) -> Report:
    """Run every enabled rule over every node of ``plan``.

    Args:
        plan: the parsed plan to diagnose.
        thresholds: cut-offs to use; defaults to :class:`Thresholds`.
        rules: rule list to run; defaults to the global :data:`RULES` registry.
        disabled: rule ids to skip.

    Returns:
        A :class:`~spatial_explain.findings.Report` whose findings are ordered
        by severity, then by their position in the plan tree.
    """
    skip = disabled or set()
    context = Context(plan=plan, thresholds=thresholds or Thresholds())
    active = [item for item in (rules if rules is not None else RULES) if item.id not in skip]
    report = Report(plan=plan)

    # (severity rank, plan position, rule id) keeps the output ordering stable.
    ranked: list[tuple[int, int, str, Finding]] = []
    for position, node in enumerate(plan.nodes()):
        for candidate in active:
            finding = candidate.apply(node, context)
            if finding is None:
                continue
            ranked.append((finding.severity.rank, position, finding.id, finding))
            report.by_node.setdefault(id(node), []).append(finding)

    ranked.sort(key=lambda item: item[:3])
    report.findings = [item[3] for item in ranked]
    for findings in report.by_node.values():
        findings.sort(key=lambda f: f.severity.rank)
    return report
