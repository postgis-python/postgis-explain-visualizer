"""Output renderers: rich terminal, JSON for CI, Markdown for review threads."""

from . import json_report, markdown, terminal

__all__ = ["terminal", "json_report", "markdown"]
