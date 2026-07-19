"""Shared fixtures: repository paths and example-plan loading."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from spatial_explain import Plan, parse_plan  # noqa: E402


@pytest.fixture(scope="session")
def examples_dir() -> Path:
    """Directory holding the checked-in sample plans."""
    return EXAMPLES


@pytest.fixture(scope="session")
def load_example() -> Callable[[str], Plan]:
    """Return a loader that parses a named file from ``examples/``."""

    def load(name: str) -> Plan:
        return parse_plan((EXAMPLES / name).read_text(encoding="utf-8"))

    return load
