"""Findings, severities and the analysis report."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from .model import Plan, PlanNode


class Severity(str, Enum):
    """How urgently a finding needs attention."""

    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"

    @property
    def rank(self) -> int:
        """Sort key: 0 for the most severe."""
        return _SEVERITY_ORDER[self]

    def at_least(self, threshold: "Severity") -> bool:
        """True when this severity is as severe as ``threshold`` or worse."""
        return self.rank <= threshold.rank


_SEVERITY_ORDER: dict[Severity, int] = {
    Severity.CRITICAL: 0,
    Severity.WARNING: 1,
    Severity.INFO: 2,
}


@dataclass(frozen=True)
class Diagnosis:
    """The variable half of a finding, returned by a rule.

    Rule metadata (id, title, default severity, docs URL) lives on the
    :class:`~spatial_explain.rules.Rule`; a rule only has to describe what it
    saw and what to do about it.
    """

    explanation: str
    suggestion: str
    evidence: dict[str, Any] = field(default_factory=dict)
    ddl: Optional[str] = None
    severity: Optional[Severity] = None


@dataclass(frozen=True)
class Finding:
    """A single diagnosed problem, bound to the node that triggered it."""

    id: str
    severity: Severity
    title: str
    explanation: str
    suggestion: str
    node_path: str
    node_type: str
    relation: Optional[str] = None
    evidence: dict[str, Any] = field(default_factory=dict)
    ddl: Optional[str] = None
    docs_url: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form, used by the JSON and Markdown renderers."""
        return {
            "id": self.id,
            "severity": self.severity.value,
            "title": self.title,
            "explanation": self.explanation,
            "suggestion": self.suggestion,
            "node_path": self.node_path,
            "node_type": self.node_type,
            "relation": self.relation,
            "evidence": self.evidence,
            "ddl": self.ddl,
            "docs_url": self.docs_url,
        }


@dataclass
class Report:
    """The result of running the rule engine over a plan."""

    plan: Plan
    findings: list[Finding] = field(default_factory=list)
    #: Findings indexed by ``id()`` of the node that produced them.
    by_node: dict[int, list[Finding]] = field(default_factory=dict)

    def for_node(self, node: PlanNode) -> list[Finding]:
        """Findings attached to ``node``, most severe first."""
        return self.by_node.get(id(node), [])

    def counts(self) -> dict[str, int]:
        """Number of findings per severity, including zero-count severities."""
        tally = {severity.value: 0 for severity in Severity}
        for finding in self.findings:
            tally[finding.severity.value] += 1
        return tally

    def worst_severity(self) -> Optional[Severity]:
        """The most severe severity present, or ``None`` when clean."""
        if not self.findings:
            return None
        return min((finding.severity for finding in self.findings), key=lambda s: s.rank)

    def exceeds(self, threshold: Severity) -> bool:
        """True when any finding is at or above ``threshold``."""
        return any(finding.severity.at_least(threshold) for finding in self.findings)
