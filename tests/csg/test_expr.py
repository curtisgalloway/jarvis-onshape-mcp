"""Safe expression evaluator for build_part params."""

import math

import pytest

from onshape_mcp.csg import BuildError, evaluate, evaluate_params


def test_numbers_and_arithmetic():
    assert evaluate(3, {}, "p") == 3.0
    assert evaluate("2 + 3 * 4", {}, "p") == 14.0
    assert evaluate("2 ** 3", {}, "p") == 8.0
    assert evaluate("-(1 + 1)", {}, "p") == -2.0


def test_names_and_functions_use_degrees():
    assert evaluate("w / 2", {"w": 10}, "p") == 5.0
    assert evaluate("sin(30)", {}, "p") == pytest.approx(0.5)
    assert evaluate("max(1, 5, 3) + min(4, 2) + abs(-1) + sqrt(9)", {}, "p") == 11.0
    assert evaluate("pi", {}, "p") == pytest.approx(math.pi)


def test_params_resolve_in_order():
    assert evaluate_params({"a": 2, "b": "a * 3"}) == {"a": 2.0, "b": 6.0}
    with pytest.raises(BuildError):
        evaluate_params({"b": "a * 3", "a": 2})


@pytest.mark.parametrize(
    "bad",
    [
        "__import__('os')",
        "(1).real",
        "[1, 2]",
        "'x'",
        "lambda: 1",
        "1 if 1 else 2",
        "unknown + 1",
        "1 / 0",
        "2 ** 1000",
        "1 +",
        True,
        None,
    ],
)
def test_rejects_unsafe_or_bad(bad):
    with pytest.raises(BuildError) as exc:
        evaluate(bad, {}, "parts.x/box")
    assert exc.value.path == "parts.x/box"


def test_nested_power_overflows_fast_instead_of_hanging():
    with pytest.raises(BuildError):
        evaluate("(9**60)**60", {}, "p")


def test_negative_base_fractional_power_is_an_error():
    with pytest.raises(BuildError, match="no real value"):
        evaluate("(-8)**0.5", {}, "p")
