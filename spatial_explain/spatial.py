"""Recognition of PostGIS constructs inside EXPLAIN condition strings.

EXPLAIN gives us conditions as deparsed SQL text, so all spatial reasoning in
this tool is ultimately textual. The helpers here keep that text handling in one
place, with a deliberately conservative bias: it is better to miss a finding than
to emit a confident diagnosis about a query we misread.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

#: Exact predicates that PostGIS implements with a bounding-box index prefilter.
INDEX_ASSISTED_PREDICATES: frozenset[str] = frozenset(
    {
        "st_intersects",
        "st_contains",
        "st_containsproperly",
        "st_within",
        "st_covers",
        "st_coveredby",
        "st_overlaps",
        "st_crosses",
        "st_touches",
        "st_equals",
        "st_dwithin",
        "st_dfullywithin",
        "st_3ddwithin",
        "st_pointinsidecircle",
    }
)

#: Functions that measure rather than test, and so cannot drive an index alone.
MEASURING_FUNCTIONS: frozenset[str] = frozenset(
    {
        "st_distance",
        "st_distancesphere",
        "st_distancespheroid",
        "st_3ddistance",
        "st_length",
        "st_area",
        "st_perimeter",
    }
)

#: Functions that transform geometry and therefore defeat an index on the input.
TRANSFORMING_FUNCTIONS: frozenset[str] = frozenset(
    {
        "st_transform",
        "st_setsrid",
        "st_buffer",
        "st_centroid",
        "st_simplify",
        "st_simplifypreservetopology",
        "st_snaptogrid",
        "st_makevalid",
        "st_force2d",
        "st_reverse",
        "st_envelope",
        "st_pointonsurface",
        "st_collect",
        "st_union",
        "st_segmentize",
    }
)

#: Bounding-box and KNN operators provided by PostGIS.
#:
#: PostGIS uses a different box operator per predicate, and which one appears in
#: an ``Index Cond`` depends on the predicate the planner rewrote. ST_Intersects
#: yields ``&&`` (boxes overlap), ST_Contains/ST_Covers yield ``~`` (left box
#: contains right), ST_Within/ST_CoveredBy yield ``@`` (left box contained by
#: right) and ST_Equals yields ``~=`` (boxes are the same). All four are
#: GiST-indexable, so all four count as a bounding-box prefilter.
BBOX_OPERATORS: tuple[str, ...] = ("&&", "&&&", "~", "~=", "@", "&<", "&>", "|&>", "&<|")
KNN_OPERATORS: tuple[str, ...] = ("<->", "<#>", "<<->>", "<<#>>")

#: Type names that mark a column or literal as spatial.
SPATIAL_TYPES: tuple[str, ...] = ("geometry", "geography", "raster", "box2d", "box3d")

_FUNCTION_RE = re.compile(r"\b(st_[a-z0-9_]+|_st_[a-z0-9_]+)\s*\(", re.IGNORECASE)
_CAST_RE = re.compile(r"::\s*([a-z0-9_]+)", re.IGNORECASE)
#: A column reference, with the ``alias.`` qualifier optional.
#:
#: EXPLAIN only qualifies column names when more than one relation is in scope,
#: so a single-table plan prints ``st_intersects(geom, ...)`` and the qualifier
#: has to be optional or that plan yields no column at all. The lookbehind keeps
#: the match off the tail of an identifier and off cast targets (``::geometry``),
#: and the lookahead skips function names.
_COLUMN_RE = re.compile(
    r"(?<![\w.:])(?:(?P<qualifier>[a-z_][a-z0-9_]*)\.)?(?P<column>[a-z_][a-z0-9_]*)\b(?!\s*\()",
    re.IGNORECASE,
)
_BOUND_RE = re.compile(
    r"""^\s*(?P<op><=?)\s*
        (?P<bound>'[^']*'|[\w.$]+)
        (?P<cast>::[a-z_]+(?:\s+(?:precision|varying))?)?""",
    re.VERBOSE | re.IGNORECASE,
)
_LITERAL_RE = re.compile(r"^\s*(?:'|\d|\(|-\d)")
_LONG_HEX_RE = re.compile(r"'([0-9A-Fa-f]{40,})'")
#: A PostGIS bounding-box operator used as a standalone token.
#:
#: The guards keep look-alike PostgreSQL operators out: ``~~``/``!~~`` (LIKE),
#: ``~*`` (case-insensitive regex match), ``@>``/``<@`` (containment on arrays
#: and ranges) and ``@@`` (text search).
_BBOX_OPERATOR_RE = re.compile(
    r"""
    &&&?                 # && (overlaps) and &&& (3D overlaps)
    | \|&>               # |&> (overlaps or is above)
    | &<\|               # &<| (overlaps or is below)
    | &[<>]              # &< and &> (overlaps or is left/right of)
    | (?<![~!])~=?(?![~*=])  # ~ (contains) and ~= (same as)
    | (?<![@<>~!])@(?![>@])  # @ (contained by)
    """,
    re.VERBOSE,
)


def abbreviate(expression: str) -> str:
    """Shorten the inlined WKB literals EXPLAIN prints in full.

    A single polygon constant can run to thousands of hex characters and would
    otherwise drown out the part of the condition a reader cares about.
    """
    return _LONG_HEX_RE.sub(
        lambda match: f"'{match.group(1)[:16]}…+{len(match.group(1)) - 16} hex'", expression
    )


def functions_in(expression: Optional[str]) -> set[str]:
    """Lowercased names of every ``st_*`` function called in ``expression``."""
    if not expression:
        return set()
    return {match.group(1).lower() for match in _FUNCTION_RE.finditer(expression)}


def has_spatial_operator(expression: Optional[str], operators: Iterable[str]) -> bool:
    """True when any of ``operators`` appears in ``expression``."""
    if not expression:
        return False
    return any(operator in expression for operator in operators)


def has_bbox_prefilter(expression: Optional[str]) -> bool:
    """True when the expression contains a bounding-box operator.

    Any of the GiST-indexable box operators counts, not just ``&&``: real plans
    show ``~`` for ST_Contains, ``@`` for ST_Within and ``~=`` for ST_Equals,
    and treating those as "no prefilter" misreads a perfectly indexed scan.
    """
    if not expression:
        return False
    return bool(_BBOX_OPERATOR_RE.search(_without_string_literals(expression)))


def _without_string_literals(expression: str) -> str:
    """Blank out single-quoted literals so operator scans cannot match inside them."""
    return re.sub(r"'(?:[^']|'')*'", "''", expression)


def has_knn_operator(expression: Optional[str]) -> bool:
    """True when the expression uses a KNN distance operator such as ``<->``."""
    return has_spatial_operator(expression, KNN_OPERATORS)


def mentions_spatial_type(expression: Optional[str]) -> bool:
    """True when a cast or type name in the expression is spatial."""
    if not expression:
        return False
    casts = {match.group(1).lower() for match in _CAST_RE.finditer(expression)}
    return any(cast in SPATIAL_TYPES for cast in casts)


def is_spatial_expression(expression: Optional[str]) -> bool:
    """True when the expression looks like it touches geometry or geography.

    Detection is by any of: a PostGIS function call, a bounding-box or KNN
    operator, or a cast to a spatial type.
    """
    if not expression:
        return False
    if functions_in(expression):
        return True
    if has_knn_operator(expression) or has_bbox_prefilter(expression):
        return True
    return mentions_spatial_type(expression)


def index_assisted_predicates(expression: Optional[str]) -> set[str]:
    """Exact PostGIS predicates in ``expression`` that a GiST index can serve."""
    return functions_in(expression) & INDEX_ASSISTED_PREDICATES


@dataclass(frozen=True)
class Call:
    """One parsed function call found inside a condition expression."""

    name: str
    arguments: tuple[str, ...]
    start: int
    end: int

    @property
    def text(self) -> str:
        """The call rendered back as SQL, e.g. ``st_distance(a.geom, b.geom)``."""
        return f"{self.name}({', '.join(self.arguments)})"


def find_calls(expression: Optional[str], names: Iterable[str]) -> list[Call]:
    """Find calls to any of ``names`` in ``expression``, with their arguments.

    Uses a paren-matching scan rather than a regex so that nested calls such as
    ``st_distance(a.geom, st_transform(b.geom, 4326))`` are read correctly.
    String literals are skipped, which matters because EXPLAIN inlines WKB
    constants containing arbitrary characters.
    """
    if not expression:
        return []
    wanted = {name.lower() for name in names}
    calls: list[Call] = []
    for match in _FUNCTION_RE.finditer(expression):
        name = match.group(1).lower()
        if name not in wanted:
            continue
        open_paren = expression.index("(", match.start(1))
        close_paren = _matching_paren(expression, open_paren)
        if close_paren is None:
            continue
        inner = expression[open_paren + 1 : close_paren]
        calls.append(
            Call(
                name=name,
                arguments=tuple(_split_arguments(inner)),
                start=match.start(1),
                end=close_paren + 1,
            )
        )
    return calls


def _matching_paren(expression: str, open_index: int) -> Optional[int]:
    """Index of the ``)`` closing the ``(`` at ``open_index``, or ``None``."""
    depth = 0
    in_string = False
    index = open_index
    while index < len(expression):
        character = expression[index]
        if in_string:
            if character == "'":
                # A doubled quote is an escaped quote, not a terminator.
                if index + 1 < len(expression) and expression[index + 1] == "'":
                    index += 1
                else:
                    in_string = False
        elif character == "'":
            in_string = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _split_arguments(inner: str) -> list[str]:
    """Split a call's argument list on top-level commas."""
    arguments: list[str] = []
    depth = 0
    in_string = False
    start = 0
    for index, character in enumerate(inner):
        if in_string:
            if character == "'":
                in_string = False
        elif character == "'":
            in_string = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            arguments.append(inner[start:index].strip())
            start = index + 1
    tail = inner[start:].strip()
    if tail or arguments:
        arguments.append(tail)
    return arguments


def distance_comparisons(expression: Optional[str]) -> list[tuple[Call, str, str]]:
    """Extract ``ST_Distance(a, b) <= bound`` comparisons.

    Returns ``(call, operator, bound)`` triples. Only the less-than family is
    returned: ``ST_Distance(...) > x`` is an exclusion test and has no
    ``ST_DWithin`` rewrite.
    """
    found: list[tuple[Call, str, str]] = []
    for call in find_calls(expression, MEASURING_FUNCTIONS):
        if not call.name.startswith("st_distance") and call.name != "st_3ddistance":
            continue
        assert expression is not None  # guaranteed: find_calls returned a hit
        bound = _BOUND_RE.match(expression[call.end :])
        if bound:
            literal = bound.group("bound") + (bound.group("cast") or "")
            found.append((call, bound.group("op"), literal))
    return found


def is_column_reference(argument: str) -> bool:
    """True when ``argument`` looks like a column rather than a literal.

    Used to tell ``ST_Transform(t.geom, 4326)`` — which defeats an index on
    ``t.geom`` — from ``ST_Transform('SRID=4326;POINT(0 0)'::geometry, 3857)``,
    which is constant-folded and harmless.
    """
    stripped = argument.strip()
    if not stripped or _LITERAL_RE.match(stripped):
        return False
    if stripped.startswith("$"):
        return False
    return bool(re.match(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$", stripped, re.IGNORECASE))


#: Column names that conventionally hold geometry or geography in PostGIS.
GEOMETRY_COLUMN_NAMES: frozenset[str] = frozenset(
    {
        "geom",
        "geog",
        "geometry",
        "geography",
        "the_geom",
        "the_geog",
        "shape",
        "location",
        "wkb_geometry",
        "centroid",
        "boundary",
        "footprint",
    }
)


def spatial_columns(expression: Optional[str]) -> list[str]:
    """Column references that plausibly name geometry, qualified or not.

    Uses the near-universal PostGIS naming conventions (``geom``, ``geog``,
    ``the_geom``, ``shape``, ``location``, ``wkb_geometry``) because EXPLAIN
    output does not carry column types. References keep whatever qualifier the
    plan used, so ``p.geom`` and a bare ``geom`` are both returned as written.
    """
    if not expression:
        return []
    candidates: list[str] = []
    for match in _COLUMN_RE.finditer(_without_string_literals(expression)):
        if match.group("column").lower() not in GEOMETRY_COLUMN_NAMES:
            continue
        qualifier = match.group("qualifier")
        reference = f"{qualifier}.{match.group('column')}" if qualifier else match.group("column")
        if reference not in candidates:
            candidates.append(reference)
    return candidates


def guess_geometry_column(expression: Optional[str], relation: Optional[str]) -> Optional[str]:
    """Best guess at the indexable geometry column on ``relation``.

    Prefers a reference qualified with the relation or its alias; falls back to
    the first spatial-looking column mentioned. Returns ``None`` when nothing in
    the expression looks like a geometry column, which callers use to decide
    whether emitting concrete DDL is safe.
    """
    candidates = spatial_columns(expression)
    if not candidates:
        return None
    if relation:
        for candidate in candidates:
            qualifier, separator, column = candidate.partition(".")
            if separator and qualifier.lower() == relation.lower():
                return column
    # An unqualified reference belongs to the only relation in scope, which is
    # the one the caller is asking about.
    for candidate in candidates:
        if "." not in candidate:
            return candidate
    return candidates[0].split(".", 1)[1]

