#!/usr/bin/env python3
"""Verify the analyzer against EXPLAIN output from a real PostgreSQL server.

The offline suite runs against plans checked into ``tests/fixtures/real_plans``,
all of them captured once from PostgreSQL 16 / PostGIS 3.4. That pins the
behaviour we have seen, but it cannot catch the thing this tool is most exposed
to: PostgreSQL changes what EXPLAIN prints between major versions, and the text
parser reconstructs a tree from that printout.

This script closes that gap. It builds a small spatial schema on a live server,
runs a fixed set of queries chosen to provoke known pathologies, captures the
resulting plan in **both** ``FORMAT JSON`` and plain text, and asserts that:

* both captures parse without error;
* both reach the *same* verdict — the set of finding ids must be identical,
  because a text-parser regression usually shows up as findings that silently
  stop firing;
* the finding the scenario exists to provoke is actually present;
* the healthy scenarios produce no findings at all;
* the plan really has the shape the scenario assumes. Without this last check a
  planner that quietly switched from a bitmap scan to a sequential scan would
  make the assertion vacuous rather than failing it.

Usage::

    export PGEV_DSN=postgresql://postgres:postgres@localhost:5432/postgres
    python tests/live/verify_against_server.py

    # or explicitly, against anything you can reach
    python tests/live/verify_against_server.py --dsn postgresql://... --save-dir /tmp/plans

Exits 0 when every scenario matches, 1 on a verification failure, 2 when the
server could not be reached or prepared.

Requires ``psycopg`` (see ``requirements-live.txt``); the offline test suite
does not, and must never.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from spatial_explain import parse_plan  # noqa: E402
from spatial_explain.model import Plan, PlanParseError  # noqa: E402
from spatial_explain.rules import analyze  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_SETUP = 2

#: A point and an envelope in the middle of the fixture extent. Both are small
#: enough that every scenario returns well under a hundred rows, which keeps the
#: row-count-driven rules (misestimation, loose prefilter, cold cache) below
#: their thresholds and out of the healthy scenarios' results.
PROBE_POINT = "ST_SetSRID(ST_MakePoint(-5.0, 45.0), 4326)"
PROBE_BOX = "ST_MakeEnvelope(-5.0, 45.0, -4.7, 45.3, 4326)"
PROBE_BOX_3857 = "ST_MakeEnvelope(-556597, 5621521, -523185, 5668754, 3857)"


@dataclass(frozen=True)
class Scenario:
    """One query, the verdict it must produce, and the plan shape it assumes."""

    name: str
    sql: str
    #: Finding ids that MUST be present. Empty means "this plan is healthy".
    expect: frozenset[str] = frozenset()
    #: Finding ids that MAY be present without failing the run. Used only where
    #: a threshold-driven rule can legitimately differ between server versions.
    allow: frozenset[str] = frozenset()
    #: Substrings, each of which must match at least one node type in the plan.
    #: This is what stops a changed planner choice from making `expect` vacuous.
    require_nodes: tuple[str, ...] = ()
    #: Substrings that must NOT appear as a node type.
    forbid_nodes: tuple[str, ...] = ()
    #: Index names that must appear somewhere in the plan.
    require_indexes: tuple[str, ...] = ()
    #: SET statements applied for this scenario only, then reset. Every use is
    #: spelled out in `why` so a forced plan is never mistaken for a chosen one.
    settings: tuple[str, ...] = ()
    why: str = ""

    @property
    def healthy(self) -> bool:
        return not self.expect


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        name="missing_gist_index",
        sql=f"SELECT count(*) FROM parcels_noidx p WHERE ST_Intersects(p.geom, {PROBE_BOX})",
        expect=frozenset({"missing-gist-index"}),
        allow=frozenset({"spatial-row-misestimate"}),
        require_nodes=("Seq Scan",),
        why=(
            "parcels_noidx has no GiST index, so the sequential scan is forced by the "
            "absence of an index rather than by a planner setting."
        ),
    ),
    Scenario(
        name="st_distance_not_sargable",
        sql=(
            f"SELECT count(*) FROM sensors s WHERE ST_Distance(s.geom, {PROBE_POINT}) < 0.05"
        ),
        expect=frozenset({"st-distance-not-sargable"}),
        allow=frozenset({"spatial-row-misestimate"}),
        require_nodes=("Seq Scan",),
        why=(
            "sensors *is* GiST-indexed; ST_Distance(...) < x is not an indexable operator, "
            "so the server has no choice but to measure every row. That is the point of the "
            "scenario: the index exists and is still unusable."
        ),
    ),
    Scenario(
        name="knn_without_index",
        sql=(
            f"SELECT id FROM sensors_noidx s ORDER BY s.geom <-> {PROBE_POINT} LIMIT 5"
        ),
        expect=frozenset({"knn-without-index"}),
        require_nodes=("Sort",),
        why=(
            "sensors_noidx has no GiST index, so the <-> ordering cannot be answered by an "
            "index walk and every row must be measured and sorted."
        ),
    ),
    Scenario(
        name="transform_defeats_index",
        sql=(
            "SELECT count(*) FROM parcels p "
            f"WHERE ST_Intersects(ST_Transform(p.geom, 3857), {PROBE_BOX_3857})"
        ),
        expect=frozenset({"transform-defeats-index"}),
        allow=frozenset({"spatial-row-misestimate"}),
        require_nodes=("Seq Scan",),
        why=(
            "parcels has a GiST index on geom, but the predicate compares ST_Transform(geom, "
            "3857) — a value the index does not store — so the index cannot be used. No planner "
            "setting is involved."
        ),
    ),
    Scenario(
        name="healthy_dwithin",
        sql=(
            f"SELECT count(*) FROM parcels p WHERE ST_DWithin(p.geom, {PROBE_POINT}, 0.05)"
        ),
        require_nodes=("Index",),
        require_indexes=("parcels_geom_idx",),
        why=(
            "The GiST index is selective enough here that the planner picks it unprompted; "
            "require_indexes fails the run if it ever stops doing so, so a silent switch to a "
            "sequential scan cannot turn this into a vacuous 'no findings' pass."
        ),
    ),
    Scenario(
        name="healthy_knn",
        sql=f"SELECT id FROM sensors s ORDER BY s.geom <-> {PROBE_POINT} LIMIT 5",
        forbid_nodes=("Sort",),
        require_nodes=("Index Scan",),
        require_indexes=("sensors_geom_idx",),
        why=(
            "Index-assisted KNN: the GiST index is walked in distance order, so no Sort node "
            "should appear. forbid_nodes is the assertion that this is still true — it is the "
            "behaviour most likely to drift between PostGIS releases."
        ),
    ),
)


@dataclass
class Outcome:
    """The result of checking one scenario."""

    scenario: Scenario
    json_ids: set[str] = field(default_factory=set)
    text_ids: set[str] = field(default_factory=set)
    node_types: tuple[str, ...] = ()
    failures: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


# ---------------------------------------------------------------------------
# Server interaction
# ---------------------------------------------------------------------------


def connect(dsn: str):
    """Open a connection, importing psycopg lazily so the offline suite stays clean."""
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise SystemExit(
            "psycopg is required to talk to a live server.\n"
            "  pip install -r requirements-live.txt"
        ) from exc
    return psycopg.connect(dsn, autocommit=True)


def server_version(connection) -> str:
    """A short ``PostgreSQL 16.4 / PostGIS 3.4.2`` banner for the report."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW server_version")
        postgres = str(cursor.fetchone()[0]).split()[0]
        cursor.execute("SELECT postgis_lib_version()")
        postgis = str(cursor.fetchone()[0])
    return f"PostgreSQL {postgres} / PostGIS {postgis}"


def build_schema(connection) -> None:
    """Create and populate the fixture tables."""
    with connection.cursor() as cursor:
        cursor.execute(SCHEMA_PATH.read_text(encoding="utf-8"))


def capture(connection, scenario: Scenario) -> tuple[str, str]:
    """Return the JSON and text EXPLAIN captures for one scenario.

    The query is executed once before either capture so that both plans are
    measured against a warm buffer cache. Without that the first EXPLAIN pays
    every physical read and the cold-cache rule fires on a plan the scenario was
    not written to exercise.
    """
    with connection.cursor() as cursor:
        for setting in scenario.settings:
            cursor.execute(setting)
        try:
            cursor.execute(scenario.sql)
            cursor.fetchall()

            cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {scenario.sql}")
            json_text = _flatten(cursor.fetchall())

            cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS) {scenario.sql}")
            text = _flatten(cursor.fetchall())
        finally:
            for setting in scenario.settings:
                name = re.sub(r"^\s*SET\s+", "", setting, flags=re.IGNORECASE).split("=")[0]
                cursor.execute(f"RESET {name.strip()}")
    return json_text, text


def _flatten(rows: Sequence[Sequence[object]]) -> str:
    """Join an EXPLAIN result set into the text a user would have copied out.

    ``FORMAT JSON`` comes back as a single row holding an already-decoded list;
    the text format comes back as one row per printed line.
    """
    import json as _json

    if len(rows) == 1 and not isinstance(rows[0][0], str):
        return _json.dumps(rows[0][0], indent=2)
    return "\n".join(str(row[0]) for row in rows)


# ---------------------------------------------------------------------------
# Checking
# ---------------------------------------------------------------------------


def finding_ids(plan: Plan) -> set[str]:
    """The set of finding ids the rule engine produces for ``plan``."""
    return {finding.id for finding in analyze(plan).findings}


def check(scenario: Scenario, json_text: str, text: str) -> Outcome:
    """Parse both captures, run the rules, and collect every mismatch."""
    outcome = Outcome(scenario=scenario)

    plans: dict[str, Optional[Plan]] = {}
    for label, raw, fmt in (("json", json_text, "json"), ("text", text, "text")):
        try:
            plans[label] = parse_plan(raw, fmt)
        except PlanParseError as exc:
            plans[label] = None
            outcome.failures.append(f"{label} capture did not parse: {exc}")

    json_plan, text_plan = plans.get("json"), plans.get("text")
    if json_plan is None or text_plan is None:
        return outcome

    outcome.json_ids = finding_ids(json_plan)
    outcome.text_ids = finding_ids(text_plan)
    outcome.node_types = tuple(node.node_type for node in text_plan.nodes())

    if outcome.json_ids != outcome.text_ids:
        outcome.failures.append(
            "the two formats disagree — "
            f"json-only {sorted(outcome.json_ids - outcome.text_ids) or '[]'}, "
            f"text-only {sorted(outcome.text_ids - outcome.json_ids) or '[]'}"
        )

    outcome.failures.extend(_structural_problems(json_plan, text_plan))

    for label, plan, ids in (("json", json_plan, outcome.json_ids), ("text", text_plan, outcome.text_ids)):
        missing = scenario.expect - ids
        if missing:
            outcome.failures.append(
                f"{label}: expected finding(s) {sorted(missing)} did not fire "
                f"(got {sorted(ids) or '[]'})"
            )
        unexpected = ids - scenario.expect - scenario.allow
        if unexpected:
            outcome.failures.append(
                f"{label}: unexpected finding(s) {sorted(unexpected)}"
                + (" — this scenario must report nothing at all" if scenario.healthy else "")
            )
        outcome.failures.extend(f"{label}: {problem}" for problem in _shape_problems(scenario, plan))

    return outcome


#: Node attributes the two parsers must recover identically from the same plan.
#:
#: Comparing finding ids alone is too coarse to catch parser drift: a text
#: parser that lost a counter usually still reaches the same verdict on these
#: deliberately small fixtures, and the regression only surfaces later on a real
#: user's plan. Comparing the recovered fields catches it immediately.
_COMPARED_FIELDS: tuple[str, ...] = (
    "node_type",
    "relation",
    "index_name",
    "plan_rows",
    "actual_rows",
    "actual_loops",
    "rows_removed_by_filter",
    "rows_removed_by_index_recheck",
    "rows_removed_by_join_filter",
)


def _equivalent(left: object, right: object) -> bool:
    """Compare two recovered field values, treating a missing counter as zero."""
    if isinstance(left, (int, float)) or isinstance(right, (int, float)):
        return (left or 0) == (right or 0)
    return left == right


def _structural_problems(json_plan: Plan, text_plan: Plan) -> Iterable[str]:
    """Compare what each parser recovered from the same plan, node by node.

    A zero counter is treated as equivalent to a missing one: the JSON format
    always emits ``"Rows Removed by Filter": 0``, while the text format omits
    the line entirely when nothing was removed. That is a formatting difference,
    not a parsing failure.
    """
    json_nodes, text_nodes = json_plan.nodes(), text_plan.nodes()
    if len(json_nodes) != len(text_nodes):
        yield (
            f"parsers recovered different trees: json has {len(json_nodes)} nodes "
            f"({', '.join(n.node_type for n in json_nodes)}), text has {len(text_nodes)} "
            f"({', '.join(n.node_type for n in text_nodes)})"
        )
        return

    for json_node, text_node in zip(json_nodes, text_nodes):
        for attribute in _COMPARED_FIELDS:
            left, right = getattr(json_node, attribute), getattr(text_node, attribute)
            if _equivalent(left, right):
                continue
            yield (
                f"{json_node.node_type}: parsers disagree on {attribute} — "
                f"json={left!r}, text={right!r}"
            )
        left_hit, right_hit = json_node.buffers.shared_hit, text_node.buffers.shared_hit
        if left_hit != right_hit:
            yield (
                f"{json_node.node_type}: parsers disagree on buffers.shared_hit — "
                f"json={left_hit!r}, text={right_hit!r}"
            )


def _shape_problems(scenario: Scenario, plan: Plan) -> Iterable[str]:
    """Complain when the plan is not the shape the scenario was written for."""
    node_types = [node.node_type for node in plan.nodes()]
    indexes = {node.index_name for node in plan.nodes() if node.index_name}

    for needle in scenario.require_nodes:
        if not any(needle in node_type for node_type in node_types):
            yield (
                f"no {needle!r} node in the plan, so the assertion would have been vacuous "
                f"(nodes: {', '.join(node_types)})"
            )
    for needle in scenario.forbid_nodes:
        if any(needle in node_type for node_type in node_types):
            yield f"unexpected {needle!r} node in the plan (nodes: {', '.join(node_types)})"
    for index in scenario.require_indexes:
        if index not in indexes:
            yield (
                f"index {index!r} was not used (indexes in plan: "
                f"{', '.join(sorted(indexes)) or 'none'})"
            )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def report(banner: str, outcomes: Sequence[Outcome]) -> None:
    """Print a per-scenario table, then a detailed diff for anything that failed."""
    width = max(len(outcome.scenario.name) for outcome in outcomes)
    print(f"\n{banner}")
    print("-" * (width + 58))
    print(f"{'scenario'.ljust(width)}  {'result':7}  findings")
    print("-" * (width + 58))
    for outcome in outcomes:
        status = "ok" if outcome.ok else "FAIL"
        ids = ", ".join(sorted(outcome.json_ids)) or "(none)"
        print(f"{outcome.scenario.name.ljust(width)}  {status:7}  {ids}")
    print("-" * (width + 58))

    for outcome in outcomes:
        if outcome.ok:
            continue
        print(f"\nFAIL {outcome.scenario.name}")
        print(f"  query    : {outcome.scenario.sql}")
        if outcome.scenario.why:
            print(f"  rationale: {outcome.scenario.why}")
        if outcome.scenario.settings:
            print(f"  forced   : {'; '.join(outcome.scenario.settings)}")
        print(f"  expected : {sorted(outcome.scenario.expect) or '(no findings)'}")
        print(f"  json     : {sorted(outcome.json_ids) or '(no findings)'}")
        print(f"  text     : {sorted(outcome.text_ids) or '(no findings)'}")
        print(f"  nodes    : {', '.join(outcome.node_types) or '(none)'}")
        for problem in outcome.failures:
            print(f"  -> {problem}")

    passed = sum(1 for outcome in outcomes if outcome.ok)
    print(f"\n{passed}/{len(outcomes)} scenarios passed against {banner}")


def save(directory: Path, name: str, json_text: str, text: str) -> None:
    """Write both captures to disk so they can become offline fixtures."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json_text, encoding="utf-8")
    (directory / f"{name}.txt").write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_against_server.py",
        description=(
            "Run the spatial analyzer against EXPLAIN output captured from a live "
            "PostgreSQL/PostGIS server and assert the expected verdicts."
        ),
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("PGEV_DSN") or os.environ.get("DATABASE_URL"),
        help="libpq connection string (default: $PGEV_DSN, then $DATABASE_URL)",
    )
    parser.add_argument(
        "--save-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="also write every captured plan here, as <scenario>.json and <scenario>.txt",
    )
    parser.add_argument(
        "--only",
        metavar="NAME",
        action="append",
        default=[],
        help="run only the named scenario; repeatable",
    )
    parser.add_argument(
        "--skip-schema",
        action="store_true",
        help="assume the fixture tables already exist and go straight to the queries",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print the scenarios and what each one asserts, then exit",
    )
    return parser


def list_scenarios() -> None:
    for scenario in SCENARIOS:
        expected = ", ".join(sorted(scenario.expect)) or "(no findings — healthy)"
        print(f"{scenario.name}\n  expects : {expected}\n  query   : {scenario.sql}")
        if scenario.settings:
            print(f"  forced  : {'; '.join(scenario.settings)}")
        if scenario.why:
            print(f"  why     : {scenario.why}")
        print()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.list:
        list_scenarios()
        return EXIT_OK

    if not args.dsn:
        print(
            "error: no DSN. Pass --dsn or set PGEV_DSN, e.g.\n"
            "  PGEV_DSN=postgresql://postgres:postgres@localhost:5432/postgres "
            "python tests/live/verify_against_server.py",
            file=sys.stderr,
        )
        return EXIT_SETUP

    selected = [s for s in SCENARIOS if not args.only or s.name in set(args.only)]
    if not selected:
        print(f"error: no scenario matched {args.only}", file=sys.stderr)
        return EXIT_SETUP

    try:
        connection = connect(args.dsn)
    except Exception as exc:  # noqa: BLE001 - any driver error is a setup failure
        print(f"error: could not connect: {exc}", file=sys.stderr)
        return EXIT_SETUP

    with connection:
        try:
            banner = server_version(connection)
            if not args.skip_schema:
                print(f"building fixture schema on {banner} ...")
                build_schema(connection)
        except Exception as exc:  # noqa: BLE001
            print(f"error: could not prepare the server: {exc}", file=sys.stderr)
            return EXIT_SETUP

        outcomes: list[Outcome] = []
        for scenario in selected:
            json_text, text = capture(connection, scenario)
            if args.save_dir:
                save(args.save_dir, scenario.name, json_text, text)
            outcomes.append(check(scenario, json_text, text))

    report(banner, outcomes)
    return EXIT_OK if all(outcome.ok for outcome in outcomes) else EXIT_MISMATCH


if __name__ == "__main__":
    raise SystemExit(main())
