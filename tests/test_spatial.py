"""Tests for PostGIS expression recognition."""

from __future__ import annotations

import pytest

from spatial_explain import spatial


@pytest.mark.parametrize(
    "expression",
    [
        "st_intersects(a.geom, b.geom)",
        "(a.geom && b.geom)",
        "(a.geom <-> '0101'::geometry)",
        "(x.value::geography = y)",
    ],
)
def test_is_spatial_expression_accepts_spatial_forms(expression: str) -> None:
    assert spatial.is_spatial_expression(expression) is True


@pytest.mark.parametrize("expression", ["(a.id = b.id)", "(created_at > now())", "", None])
def test_is_spatial_expression_rejects_plain_sql(expression: str | None) -> None:
    assert spatial.is_spatial_expression(expression) is False


def test_functions_in_is_case_insensitive() -> None:
    assert spatial.functions_in("ST_Intersects(a, ST_Buffer(b, 1))") == {
        "st_intersects",
        "st_buffer",
    }


def test_has_knn_operator() -> None:
    assert spatial.has_knn_operator("geom <-> point") is True
    assert spatial.has_knn_operator("geom <#> point") is True
    assert spatial.has_knn_operator("geom && box") is False


def test_mentions_spatial_type_only_matches_casts() -> None:
    assert spatial.mentions_spatial_type("'abc'::geometry") is True
    assert spatial.mentions_spatial_type("'abc'::text") is False


def test_index_assisted_predicates_filters_by_name() -> None:
    expression = "(st_dwithin(a, b, 5) AND st_area(a) > 3)"
    assert spatial.index_assisted_predicates(expression) == {"st_dwithin"}


def test_find_calls_handles_nested_arguments() -> None:
    expression = "st_distance(a.geom, st_transform(b.geom, 4326)) < 100"
    calls = spatial.find_calls(expression, {"st_distance"})
    assert len(calls) == 1
    assert calls[0].arguments == ("a.geom", "st_transform(b.geom, 4326)")
    assert calls[0].text == "st_distance(a.geom, st_transform(b.geom, 4326))"


def test_find_calls_ignores_parentheses_inside_literals() -> None:
    expression = "st_intersects(g, 'POLYGON((0 0, 1 1, 1 0, 0 0))'::geometry)"
    calls = spatial.find_calls(expression, {"st_intersects"})
    assert calls[0].arguments == ("g", "'POLYGON((0 0, 1 1, 1 0, 0 0))'::geometry")


def test_find_calls_returns_nothing_for_unbalanced_input() -> None:
    assert spatial.find_calls("st_intersects(a, b", {"st_intersects"}) == []


def test_find_calls_ignores_unwanted_names() -> None:
    assert spatial.find_calls("st_area(g)", {"st_length"}) == []


def test_distance_comparisons_extracts_bound_with_cast() -> None:
    expression = "(st_distance(c.geog, s.geog) < '5000'::double precision)"
    comparisons = spatial.distance_comparisons(expression)
    assert len(comparisons) == 1
    call, operator, bound = comparisons[0]
    assert call.arguments == ("c.geog", "s.geog")
    assert operator == "<"
    assert bound == "'5000'::double precision"


def test_distance_comparisons_accepts_plain_numbers() -> None:
    call, operator, bound = spatial.distance_comparisons("st_distance(a, b) <= 250")[0]
    assert (operator, bound) == ("<=", "250")
    assert call.name == "st_distance"


def test_distance_comparisons_ignores_greater_than() -> None:
    assert spatial.distance_comparisons("st_distance(a, b) > 250") == []


def test_distance_comparisons_ignores_non_distance_measures() -> None:
    assert spatial.distance_comparisons("st_area(a) < 250") == []


def test_spatial_columns_uses_naming_conventions() -> None:
    expression = "st_intersects(p.the_geom, z.shape) AND p.id = z.id"
    assert spatial.spatial_columns(expression) == ["p.the_geom", "z.shape"]


def test_guess_geometry_column_prefers_matching_qualifier() -> None:
    expression = "st_intersects(b.geom, z.geom)"
    assert spatial.guess_geometry_column(expression, "z") == "geom"
    assert spatial.guess_geometry_column(expression, "unknown") == "geom"
    assert spatial.guess_geometry_column("a.id = b.id", "a") is None


@pytest.mark.parametrize(
    "argument, expected",
    [
        ("t.geom", True),
        ("geom", True),
        ("'0101'::geometry", False),
        ("$1", False),
        ("4326", False),
        ("(a + b)", False),
        ("", False),
    ],
)
def test_is_column_reference(argument: str, expected: bool) -> None:
    assert spatial.is_column_reference(argument) is expected

