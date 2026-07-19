"""Machine-readable JSON rendering, intended for CI consumption."""

from __future__ import annotations

import json
from typing import Any

from ..findings import Report
from ..model import Plan, PlanNode


def render(report: Report, indent: int = 2) -> str:
    """Serialize ``report`` as a JSON document.

    The shape is stable: ``plan`` mirrors the normalized node tree, ``findings``
    is ordered by severity, and ``summary`` carries the counts a CI job needs.
    """
    return json.dumps(to_dict(report), indent=indent, sort_keys=False)


def to_dict(report: Report) -> dict[str, Any]:
    """Build the JSON-serializable document for ``report``."""
    worst = report.worst_severity()
    return {
        "summary": {
            "source_format": report.plan.source_format,
            "analyzed": report.plan.analyzed,
            "node_count": len(report.plan.nodes()),
            "planning_time_ms": report.plan.planning_time,
            "execution_time_ms": report.plan.total_time(),
            "counts": report.counts(),
            "worst_severity": worst.value if worst else None,
        },
        "findings": [finding.to_dict() for finding in report.findings],
        "plan": _plan_to_dict(report.plan, report),
    }


def _plan_to_dict(plan: Plan, report: Report) -> dict[str, Any]:
    """Serialize the plan tree, tagging each node with its finding ids."""
    return {
        "triggers": list(plan.triggers),
        "query": plan.query,
        "root": _node_to_dict(plan.root, report),
    }


def _node_to_dict(node: PlanNode, report: Report) -> dict[str, Any]:
    """Serialize one plan node and its subtree."""
    document: dict[str, Any] = {
        "node_type": node.node_type,
        "relation": node.relation,
        "alias": node.alias,
        "index_name": node.index_name,
        "path": node.path,
        "costs": {
            "startup": node.startup_cost,
            "total": node.total_cost,
            "plan_rows": node.plan_rows,
            "plan_width": node.plan_width,
        },
        "actual": {
            "rows": node.actual_rows,
            "loops": node.actual_loops,
            "total_rows": node.total_actual_rows,
            "startup_time_ms": node.actual_startup_time,
            "total_time_ms": node.actual_total_time,
            "exclusive_time_ms": node.exclusive_time,
        },
        "misestimation_factor": node.misestimation_factor,
        "conditions": node.conditions(),
        "rows_removed": {
            "filter": node.rows_removed_by_filter,
            "index_recheck": node.rows_removed_by_index_recheck,
            "join_filter": node.rows_removed_by_join_filter,
        },
        "buffers": {
            "shared_hit": node.buffers.shared_hit,
            "shared_read": node.buffers.shared_read,
            "shared_dirtied": node.buffers.shared_dirtied,
            "shared_written": node.buffers.shared_written,
            "temp_read": node.buffers.temp_read,
            "temp_written": node.buffers.temp_written,
        },
        "finding_ids": [finding.id for finding in report.for_node(node)],
        "children": [_node_to_dict(child, report) for child in node.children],
    }
    return document
