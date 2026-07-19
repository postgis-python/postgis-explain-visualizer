"""Plan parsers and automatic input-format detection."""

from __future__ import annotations

from ..model import Plan, PlanParseError
from . import json_plan, text_plan

__all__ = ["detect_format", "parse_plan", "json_plan", "text_plan"]


def detect_format(text: str) -> str:
    """Guess whether ``text`` is JSON or plain-text EXPLAIN output.

    Returns ``"json"`` or ``"text"``. Detection is by first significant
    character, which is reliable because psql's text format never starts with
    a bracket or brace.
    """
    for character in text.lstrip():
        return "json" if character in "[{" else "text"
    raise PlanParseError("input is empty")


def parse_plan(text: str, plan_format: str = "auto") -> Plan:
    """Parse ``text`` into a :class:`~spatial_explain.model.Plan`.

    Args:
        text: raw EXPLAIN output.
        plan_format: ``"auto"`` (default), ``"json"`` or ``"text"``.

    Raises:
        PlanParseError: on empty input, an unknown format name, or content that
            neither parser can interpret.
    """
    if not text.strip():
        raise PlanParseError("input is empty")
    if plan_format not in {"auto", "json", "text"}:
        raise PlanParseError(f"unknown plan format {plan_format!r}; expected auto, json or text")

    chosen = detect_format(text) if plan_format == "auto" else plan_format
    parser = json_plan if chosen == "json" else text_plan
    try:
        return parser.parse(text)
    except PlanParseError:
        if plan_format != "auto":
            raise
        # Detection is a heuristic; fall back to the other parser once.
        fallback = text_plan if chosen == "json" else json_plan
        return fallback.parse(text)
