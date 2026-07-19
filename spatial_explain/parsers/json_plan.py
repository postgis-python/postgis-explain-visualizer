"""Parser for ``EXPLAIN (FORMAT JSON)`` output.

This is the primary, robust path: PostgreSQL emits every field we care about as
structured data, so there is no guessing. Accepts the array-wrapped form that
psql produces, a bare plan object, and the ``{"Plan": ...}`` wrapper.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from ..model import Buffers, Plan, PlanNode, PlanParseError

#: JSON key -> PlanNode attribute for plain scalar copies.
_SCALAR_FIELDS: dict[str, str] = {
    "Relation Name": "relation",
    "Alias": "alias",
    "Index Name": "index_name",
    "Parent Relationship": "parent_relationship",
    "Join Type": "join_type",
    "Filter": "filter",
    "Index Cond": "index_cond",
    "Recheck Cond": "recheck_cond",
    "Join Filter": "join_filter",
    "Hash Cond": "hash_cond",
    "Merge Cond": "merge_cond",
    "Startup Cost": "startup_cost",
    "Total Cost": "total_cost",
    "Plan Rows": "plan_rows",
    "Plan Width": "plan_width",
    "Actual Rows": "actual_rows",
    "Actual Loops": "actual_loops",
    "Actual Startup Time": "actual_startup_time",
    "Actual Total Time": "actual_total_time",
    "Rows Removed by Filter": "rows_removed_by_filter",
    "Rows Removed by Index Recheck": "rows_removed_by_index_recheck",
    "Rows Removed by Join Filter": "rows_removed_by_join_filter",
    # PostgreSQL's JSON keys are "Exact Heap Blocks"/"Lossy Heap Blocks"; the
    # text format prints the same numbers as "Heap Blocks: exact=N lossy=N".
    # Both spellings are accepted so a hand-edited plan still parses.
    "Exact Heap Blocks": "heap_blocks_exact",
    "Lossy Heap Blocks": "heap_blocks_lossy",
    "Heap Blocks Exact": "heap_blocks_exact",
    "Heap Blocks Lossy": "heap_blocks_lossy",
}

#: PlanNode attributes that hold numbers rather than text.
_NUMERIC_FIELDS: frozenset[str] = frozenset(
    {
        "plan_rows",
        "plan_width",
        "actual_rows",
        "actual_loops",
        "startup_cost",
        "total_cost",
        "actual_startup_time",
        "actual_total_time",
        "rows_removed_by_filter",
        "rows_removed_by_index_recheck",
        "rows_removed_by_join_filter",
        "heap_blocks_exact",
        "heap_blocks_lossy",
    }
)

#: Numeric attributes that must stay integral.
_INTEGER_FIELDS: frozenset[str] = frozenset(
    {"plan_width", "heap_blocks_exact", "heap_blocks_lossy"}
)

_BUFFER_FIELDS: dict[str, str] = {
    "Shared Hit Blocks": "shared_hit",
    "Shared Read Blocks": "shared_read",
    "Shared Dirtied Blocks": "shared_dirtied",
    "Shared Written Blocks": "shared_written",
    "Temp Read Blocks": "temp_read",
    "Temp Written Blocks": "temp_written",
}


def parse(text: str) -> Plan:
    """Parse ``EXPLAIN (FORMAT JSON)`` text into a :class:`Plan`.

    Raises:
        PlanParseError: if the text is not valid JSON or lacks a plan object.
    """
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanParseError(f"input is not valid JSON: {exc.msg} (line {exc.lineno})") from exc
    return parse_document(document)


def parse_document(document: Any) -> Plan:
    """Build a :class:`Plan` from an already-decoded JSON document."""
    entry = _plan_entry(document)
    if not isinstance(entry, dict):
        raise PlanParseError("JSON does not contain a plan object")
    raw_plan = entry.get("Plan")
    if not isinstance(raw_plan, dict):
        raise PlanParseError("JSON plan object has no 'Plan' key")

    root = _build_node(raw_plan, depth=0, parent=None)
    triggers = tuple(
        str(trigger.get("Trigger Name", "unnamed"))
        for trigger in entry.get("Triggers", [])
        if isinstance(trigger, dict)
    )
    return Plan(
        root=root,
        planning_time=_as_float(entry.get("Planning Time")),
        execution_time=_as_float(entry.get("Execution Time")),
        triggers=triggers,
        query=entry.get("Query Text"),
        source_format="json",
    )


def _plan_entry(document: Any) -> Any:
    """Unwrap the several shapes psql and drivers use around the plan object."""
    if isinstance(document, list):
        if not document:
            raise PlanParseError("JSON plan array is empty")
        return _plan_entry(document[0])
    if isinstance(document, dict):
        if "Plan" in document:
            return document
        # Some drivers nest the psql array under a single column key.
        for value in document.values():
            if isinstance(value, (list, dict)):
                try:
                    return _plan_entry(value)
                except PlanParseError:
                    continue
    raise PlanParseError("could not locate a 'Plan' object in the JSON input")


def _build_node(raw: dict[str, Any], depth: int, parent: Optional[PlanNode]) -> PlanNode:
    """Recursively convert one raw JSON plan node into a :class:`PlanNode`."""
    node_type = raw.get("Node Type")
    if not isinstance(node_type, str):
        raise PlanParseError("plan node is missing its 'Node Type'")

    node = PlanNode(node_type=node_type, depth=depth, parent=parent)
    for key, attribute in _SCALAR_FIELDS.items():
        value = raw.get(key)
        if value is None:
            continue
        if attribute in _NUMERIC_FIELDS:
            number = _as_float(value)
            if number is None:
                continue
            setattr(node, attribute, int(number) if attribute in _INTEGER_FIELDS else number)
        else:
            setattr(node, attribute, str(value))

    node.parallel_aware = bool(raw.get("Parallel Aware", False))
    node.buffers = _build_buffers(raw)
    node.sort_key = tuple(str(key) for key in raw.get("Sort Key", []) or ())
    order_by = raw.get("Order By")
    if isinstance(order_by, str):
        node.order_by = order_by
    elif isinstance(order_by, list) and order_by:
        node.order_by = ", ".join(str(item) for item in order_by)
    elif node.sort_key and node_type in {"Sort", "Incremental Sort"}:
        node.order_by = ", ".join(node.sort_key)

    for raw_child in raw.get("Plans", []) or ():
        if isinstance(raw_child, dict):
            node.children.append(_build_node(raw_child, depth + 1, node))
    return node


def _build_buffers(raw: dict[str, Any]) -> Buffers:
    """Collect the BUFFERS counters attached to a raw JSON plan node."""
    buffers = Buffers()
    for key, attribute in _BUFFER_FIELDS.items():
        value = _as_float(raw.get(key))
        if value is not None:
            setattr(buffers, attribute, int(value))
    return buffers


def _as_float(value: Any) -> Optional[float]:
    """Coerce a JSON scalar to float, returning ``None`` when it is not numeric."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None
