"""Parser for plain-text ``EXPLAIN (ANALYZE, BUFFERS)`` output.

The text format is a rendering, not a serialization, so this parser is
best-effort by nature. It reconstructs the tree from indentation, reads the
``(cost=...)``/``(actual ...)`` trailers, and understands the detail lines that
matter for spatial diagnosis. Lines it does not recognize are ignored rather
than guessed at.

Prefer ``EXPLAIN (FORMAT JSON)`` when you control how the plan is captured.
"""

from __future__ import annotations

import re
from typing import Optional

from ..model import Plan, PlanNode, PlanParseError

_NODE_LINE_RE = re.compile(
    r"""^(?P<label>.+?)
        \s+\(cost=(?P<startup_cost>[\d.]+)\.\.(?P<total_cost>[\d.]+)
        \s+rows=(?P<plan_rows>[\d.]+)\s+width=(?P<plan_width>\d+)\)
        (?P<actual>.*)$""",
    re.VERBOSE,
)
_ACTUAL_RE = re.compile(
    r"""\(actual\s+
        (?:time=(?P<startup>[\d.]+)\.\.(?P<total>[\d.]+)\s+)?
        rows=(?P<rows>[\d.]+)\s+loops=(?P<loops>[\d.]+)\)""",
    re.VERBOSE,
)
_NEVER_EXECUTED_RE = re.compile(r"\(never executed\)")
_LABEL_RE = re.compile(
    r"""^(?P<node_type>.+?)
        (?:\s+using\s+(?P<index>[\w."]+))?
        (?:\s+on\s+(?P<target>[\w."]+)(?:\s+(?P<alias>[\w."]+))?)?$""",
    re.VERBOSE,
)
_ARROW_RE = re.compile(r"->\s{2}")
_HEAP_BLOCKS_RE = re.compile(r"(exact|lossy)=(\d+)")
_BUFFER_RE = re.compile(r"(shared|local|temp)\s+((?:\w+=\d+\s*)+)")
_BUFFER_PAIR_RE = re.compile(r"(\w+)=(\d+)")
_SUMMARY_RE = re.compile(r"^(Planning|Execution)\s+Time:\s+([\d.]+)\s*ms", re.IGNORECASE)
_TRIGGER_RE = re.compile(r"^Trigger\s+(?P<name>[\w.]+):", re.IGNORECASE)
#: Trailing sections PostgreSQL prints after the plan tree. Their indented detail
#: lines look exactly like node details, so the current node must be closed when
#: one of these headers appears or, for example, the ``Planning:`` block's
#: ``Buffers:`` line would overwrite the last plan node's buffer counters.
#: ``Worker N:`` sub-blocks are also closers: under EXPLAIN (VERBOSE, BUFFERS) a
#: worker reports its own indented ``Buffers:`` line, which belongs to the worker
#: and not to the node.
_SECTION_RE = re.compile(
    r"^(?:Planning|JIT|Settings|Query Identifier|Worker\s+\d+)\s*:",
    re.IGNORECASE,
)

#: Detail-line prefixes copied verbatim onto the current node.
_CONDITION_FIELDS: dict[str, str] = {
    "Filter": "filter",
    "Index Cond": "index_cond",
    "Recheck Cond": "recheck_cond",
    "Join Filter": "join_filter",
    "Hash Cond": "hash_cond",
    "Merge Cond": "merge_cond",
    "Order By": "order_by",
}

#: Detail-line prefixes parsed as counters.
_COUNTER_FIELDS: dict[str, str] = {
    "Rows Removed by Filter": "rows_removed_by_filter",
    "Rows Removed by Index Recheck": "rows_removed_by_index_recheck",
    "Rows Removed by Join Filter": "rows_removed_by_join_filter",
}

#: Node types where the name after ``on`` is an index, not a table.
_INDEX_TARGET_NODES: frozenset[str] = frozenset({"Bitmap Index Scan", "Parallel Bitmap Index Scan"})


def parse(text: str) -> Plan:
    """Parse plain-text EXPLAIN output into a :class:`Plan`.

    Raises:
        PlanParseError: if no plan node can be recognized in the input.
    """
    root: Optional[PlanNode] = None
    # Stack of (indent_column, node) used to attach each node to its parent.
    stack: list[tuple[int, PlanNode]] = []
    current: Optional[PlanNode] = None
    planning_time: Optional[float] = None
    execution_time: Optional[float] = None
    triggers: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        summary = _SUMMARY_RE.match(line.strip())
        if summary:
            if summary.group(1).lower() == "planning":
                planning_time = float(summary.group(2))
            else:
                execution_time = float(summary.group(2))
            current = None
            continue

        trigger = _TRIGGER_RE.match(line.strip())
        if trigger:
            triggers.append(trigger.group("name"))
            current = None
            continue

        if _SECTION_RE.match(line.strip()):
            current = None
            continue

        indent, body = _split_indent(line)
        node = _parse_node_line(body)
        if node is not None:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if stack:
                stack[-1][1].add_child(node)
            elif root is None:
                root = node
            else:
                # A second root-level node (e.g. a detached SubPlan): hang it
                # off the root so it is still analyzed.
                root.add_child(node)
            stack.append((indent, node))
            current = node
            continue

        if current is not None:
            _apply_detail(current, body)

    if root is None:
        raise PlanParseError(
            "no plan nodes found; expected text EXPLAIN output containing a '(cost=...)' trailer"
        )
    return Plan(
        root=root,
        planning_time=planning_time,
        execution_time=execution_time,
        triggers=tuple(triggers),
        source_format="text",
    )


def _split_indent(line: str) -> tuple[int, str]:
    """Return the tree column of ``line`` and its content with markers removed.

    The column is where the node's text begins: for child nodes that is just
    past the ``->  `` marker, so sibling nodes share a column and descendants
    sit further right.
    """
    arrow = _ARROW_RE.search(line)
    if arrow:
        return arrow.end(), line[arrow.end() :].strip()
    stripped = line.lstrip()
    return len(line) - len(stripped), stripped


def _parse_node_line(body: str) -> Optional[PlanNode]:
    """Build a node from a line carrying a ``(cost=...)`` trailer, else ``None``."""
    match = _NODE_LINE_RE.match(body)
    if not match:
        return None

    node = PlanNode(
        node_type="",
        startup_cost=float(match.group("startup_cost")),
        total_cost=float(match.group("total_cost")),
        plan_rows=float(match.group("plan_rows")),
        plan_width=int(match.group("plan_width")),
    )
    _apply_label(node, match.group("label").strip())

    actual = match.group("actual") or ""
    actual_match = _ACTUAL_RE.search(actual)
    if actual_match:
        node.actual_rows = float(actual_match.group("rows"))
        node.actual_loops = float(actual_match.group("loops"))
        if actual_match.group("startup") is not None:
            node.actual_startup_time = float(actual_match.group("startup"))
            node.actual_total_time = float(actual_match.group("total"))
    elif _NEVER_EXECUTED_RE.search(actual):
        node.actual_rows = 0.0
        node.actual_loops = 0.0
        node.actual_startup_time = 0.0
        node.actual_total_time = 0.0
    return node


def _apply_label(node: PlanNode, label: str) -> None:
    """Split ``Index Scan using idx on table alias`` into its components."""
    match = _LABEL_RE.match(label)
    if not match:
        node.node_type = label
        return
    node.node_type = match.group("node_type").strip()
    # The text format has no "Parallel Aware" flag; it prefixes the node type.
    node.parallel_aware = node.node_type.startswith("Parallel ")
    index = match.group("index")
    target = match.group("target")
    if index:
        node.index_name = _unquote(index)
    if target:
        if node.node_type in _INDEX_TARGET_NODES and not index:
            node.index_name = _unquote(target)
        else:
            node.relation = _unquote(target)
            alias = match.group("alias")
            if alias:
                node.alias = _unquote(alias)


def _unquote(identifier: str) -> str:
    """Strip the double quotes PostgreSQL adds around non-lowercase names."""
    return identifier.strip('"')


def _apply_detail(node: PlanNode, body: str) -> None:
    """Fold one indented detail line into ``node``."""
    key, separator, value = body.partition(":")
    if not separator:
        return
    key = key.strip()
    value = value.strip()

    attribute = _CONDITION_FIELDS.get(key)
    if attribute:
        setattr(node, attribute, value)
        return

    counter = _COUNTER_FIELDS.get(key)
    if counter:
        try:
            setattr(node, counter, float(value))
        except ValueError:
            pass
        return

    if key == "Sort Key":
        node.sort_key = tuple(part.strip() for part in value.split(",") if part.strip())
        if node.order_by is None:
            node.order_by = value
        return

    if key == "Heap Blocks":
        for kind, count in _HEAP_BLOCKS_RE.findall(value):
            if kind == "exact":
                node.heap_blocks_exact = int(count)
            else:
                node.heap_blocks_lossy = int(count)
        return

    if key == "Buffers":
        _apply_buffers(node, value)


def _apply_buffers(node: PlanNode, value: str) -> None:
    """Parse a ``Buffers: shared hit=1 read=2, temp read=3 written=4`` line."""
    for scope, counters in _BUFFER_RE.findall(value):
        for counter, count in _BUFFER_PAIR_RE.findall(counters):
            attribute = f"{scope}_{counter}"
            if hasattr(node.buffers, attribute):
                setattr(node.buffers, attribute, int(count))
