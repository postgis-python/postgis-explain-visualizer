"""Normalized plan-node tree shared by every parser, rule and renderer.

Both the JSON and the text parser produce a tree of :class:`PlanNode`. Everything
downstream (the rule engine, the renderers) only ever sees this structure, so a
parser improvement never ripples into analysis code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Optional


class PlanParseError(ValueError):
    """Raised when input cannot be interpreted as a PostgreSQL EXPLAIN plan."""


@dataclass
class Buffers:
    """Per-node buffer accounting, as reported by ``EXPLAIN (BUFFERS)``.

    Values are *inclusive* of child nodes, exactly as PostgreSQL reports them.
    """

    shared_hit: int = 0
    shared_read: int = 0
    shared_dirtied: int = 0
    shared_written: int = 0
    temp_read: int = 0
    temp_written: int = 0

    @property
    def total_shared(self) -> int:
        """Blocks touched in the shared buffer pool (hits plus reads)."""
        return self.shared_hit + self.shared_read

    @property
    def read_ratio(self) -> float:
        """Fraction of shared-buffer accesses that missed the cache (0.0-1.0)."""
        total = self.total_shared
        return self.shared_read / total if total else 0.0

    def is_empty(self) -> bool:
        """True when the plan carried no BUFFERS instrumentation for this node."""
        return not any(
            (
                self.shared_hit,
                self.shared_read,
                self.shared_dirtied,
                self.shared_written,
                self.temp_read,
                self.temp_written,
            )
        )


@dataclass
class PlanNode:
    """A single executor node in a normalized plan tree."""

    node_type: str
    relation: Optional[str] = None
    alias: Optional[str] = None
    index_name: Optional[str] = None
    parent_relationship: Optional[str] = None
    join_type: Optional[str] = None
    #: True for nodes executed by parallel workers, where ``Actual Loops`` counts
    #: workers rather than repeated executions.
    parallel_aware: bool = False

    plan_rows: float = 0.0
    plan_width: int = 0
    actual_rows: Optional[float] = None
    actual_loops: Optional[float] = None
    startup_cost: float = 0.0
    total_cost: float = 0.0
    actual_startup_time: Optional[float] = None
    actual_total_time: Optional[float] = None

    filter: Optional[str] = None
    index_cond: Optional[str] = None
    recheck_cond: Optional[str] = None
    join_filter: Optional[str] = None
    hash_cond: Optional[str] = None
    merge_cond: Optional[str] = None
    sort_key: tuple[str, ...] = ()
    order_by: Optional[str] = None
    rows_removed_by_filter: Optional[float] = None
    rows_removed_by_index_recheck: Optional[float] = None
    rows_removed_by_join_filter: Optional[float] = None
    heap_blocks_exact: Optional[int] = None
    heap_blocks_lossy: Optional[int] = None

    buffers: Buffers = field(default_factory=Buffers)
    children: list["PlanNode"] = field(default_factory=list)
    parent: Optional["PlanNode"] = field(default=None, repr=False, compare=False)
    depth: int = 0

    # -- derived numbers -------------------------------------------------

    @property
    def total_actual_rows(self) -> Optional[float]:
        """Rows across every loop, since PostgreSQL reports a per-loop average."""
        if self.actual_rows is None:
            return None
        return self.actual_rows * (self.actual_loops or 1)

    @property
    def total_actual_time(self) -> Optional[float]:
        """Wall-clock milliseconds across every loop, including child nodes.

        Parallel-aware nodes are exempt from the loop multiplication: their
        loop count is the number of workers that ran concurrently, so summing
        their per-worker time would overstate elapsed time several-fold.
        """
        if self.actual_total_time is None:
            return None
        if self.parallel_aware:
            return self.actual_total_time
        return self.actual_total_time * (self.actual_loops or 1)

    @property
    def exclusive_time(self) -> Optional[float]:
        """Time spent in this node alone, with child-node time subtracted out."""
        own = self.total_actual_time
        if own is None:
            return None
        child_time = 0.0
        for child in self.children:
            child_total = child.total_actual_time
            if child_total is not None:
                child_time += child_total
        return max(own - child_time, 0.0)

    @property
    def misestimation_factor(self) -> Optional[float]:
        """How far the planner's row estimate was off, as a factor >= 1.0.

        ``None`` when the plan was not run with ANALYZE. Row counts below one
        are floored at one so that a 0-vs-1 row difference is not reported as
        an infinite misestimate.
        """
        actual = self.total_actual_rows
        if actual is None:
            return None
        estimated = self.plan_rows * (self.actual_loops or 1)
        actual = max(actual, 1.0)
        estimated = max(estimated, 1.0)
        return max(actual / estimated, estimated / actual)

    @property
    def estimate_direction(self) -> str:
        """``"under"``, ``"over"`` or ``"exact"`` for the planner's row estimate."""
        actual = self.total_actual_rows
        if actual is None:
            return "exact"
        estimated = self.plan_rows * (self.actual_loops or 1)
        if actual > estimated:
            return "under"
        if actual < estimated:
            return "over"
        return "exact"

    @property
    def label(self) -> str:
        """Human-facing node label, e.g. ``Index Scan using idx on roads r``."""
        parts = [self.node_type]
        if self.index_name:
            parts.append(f"using {self.index_name}")
        if self.relation:
            parts.append(f"on {self.relation}")
            if self.alias and self.alias != self.relation:
                parts.append(self.alias)
        return " ".join(parts)

    @property
    def path(self) -> str:
        """Slash-separated path from the plan root, used to locate findings."""
        chain: list[str] = []
        node: Optional[PlanNode] = self
        while node is not None:
            chain.append(node.label)
            node = node.parent
        return " / ".join(reversed(chain))

    def conditions(self) -> dict[str, str]:
        """Every non-empty expression attached to this node, keyed by kind."""
        raw = {
            "Filter": self.filter,
            "Index Cond": self.index_cond,
            "Recheck Cond": self.recheck_cond,
            "Join Filter": self.join_filter,
            "Hash Cond": self.hash_cond,
            "Merge Cond": self.merge_cond,
            "Order By": self.order_by,
        }
        return {key: value for key, value in raw.items() if value}

    def walk(self) -> Iterator["PlanNode"]:
        """Yield this node then every descendant, depth first."""
        yield self
        for child in self.children:
            yield from child.walk()

    def descendants(self) -> Iterator["PlanNode"]:
        """Yield every node below this one, depth first, excluding itself."""
        for child in self.children:
            yield from child.walk()

    def add_child(self, child: "PlanNode") -> None:
        """Attach ``child``, maintaining its parent link and depth."""
        child.parent = self
        child.depth = self.depth + 1
        self.children.append(child)


@dataclass
class Plan:
    """A parsed plan: the root node plus whatever summary lines came with it."""

    root: PlanNode
    planning_time: Optional[float] = None
    execution_time: Optional[float] = None
    triggers: tuple[str, ...] = ()
    query: Optional[str] = None
    source_format: str = "json"

    @property
    def analyzed(self) -> bool:
        """True when the plan carries ANALYZE instrumentation."""
        return self.root.actual_total_time is not None

    def nodes(self) -> list[PlanNode]:
        """Every node in the tree, depth first from the root."""
        return list(self.root.walk())

    def max_exclusive_time(self) -> float:
        """Largest per-node exclusive time, used to scale the timing bars."""
        times = [n.exclusive_time or 0.0 for n in self.root.walk()]
        return max(times) if times else 0.0

    def total_time(self) -> Optional[float]:
        """Best available end-to-end runtime in milliseconds."""
        if self.execution_time is not None:
            return self.execution_time
        return self.root.total_actual_time
