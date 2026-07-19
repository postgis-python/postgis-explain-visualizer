"""Diagnose PostGIS performance problems from a PostgreSQL EXPLAIN plan.

Typical use from Python::

    from spatial_explain import analyze, parse_plan

    plan = parse_plan(open("plan.json").read())
    report = analyze(plan)
    for finding in report.findings:
        print(finding.severity.value, finding.id, finding.title)

The command line entry point is ``python -m spatial_explain``.
"""

from .findings import Diagnosis, Finding, Report, Severity
from .model import Buffers, Plan, PlanNode, PlanParseError
from .parsers import detect_format, parse_plan
from .rules import RULES, Context, Rule, Thresholds, analyze

__all__ = [
    "Buffers",
    "Context",
    "Diagnosis",
    "Finding",
    "Plan",
    "PlanNode",
    "PlanParseError",
    "RULES",
    "Report",
    "Rule",
    "Severity",
    "Thresholds",
    "analyze",
    "detect_format",
    "parse_plan",
]

__version__ = "1.0.0"
