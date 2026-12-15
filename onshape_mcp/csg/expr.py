"""Safe arithmetic for build_part params and numeric fields.

Expressions are parsed with `ast` and walked against a whitelist: numbers,
names bound in the environment, `+ - * / % **`, unary signs, parentheses and
a few math functions. Nothing else (attribute access, subscripts, lambdas,
strings, comprehensions) is accepted, and `eval` is never called.
Trigonometry takes degrees, matching the rest of the tool.
"""

from __future__ import annotations

import ast
import math
import operator
from typing import Any, Callable, Dict, Mapping

from .errors import BuildError

_MAX_EXPR_LEN = 500
_MAX_EXPONENT = 64

_BINOPS: Dict[type, Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY: Dict[type, Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_FUNCS: Dict[str, Callable[..., float]] = {
    "min": min,
    "max": max,
    "abs": abs,
    "sqrt": math.sqrt,
    "sin": lambda a: math.sin(math.radians(a)),
    "cos": lambda a: math.cos(math.radians(a)),
    "tan": lambda a: math.tan(math.radians(a)),
}

_CONSTANTS = {"pi": math.pi}


def evaluate(value: Any, env: Mapping[str, float], path: str) -> float:
    """Return `value` as a finite float.

    `value` is a number (bool excluded) or an expression string. `env` binds
    the param names usable in the expression. Errors carry `path`.
    """
    if isinstance(value, bool):
        raise BuildError(path, f"expected a number or expression, got {value!r}")
    if isinstance(value, (int, float)):
        return _finite(float(value), path, value)
    if not isinstance(value, str):
        raise BuildError(path, f"expected a number or expression, got {value!r}")
    if len(value) > _MAX_EXPR_LEN:
        raise BuildError(path, f"expression longer than {_MAX_EXPR_LEN} characters")
    try:
        tree = ast.parse(value.strip(), mode="eval")
    except SyntaxError as e:
        raise BuildError(path, f"bad expression {value!r}: {e.msg}") from None
    try:
        result = _walk(tree.body, env, path, value)
    except BuildError:
        raise
    except ZeroDivisionError:
        raise BuildError(path, f"division by zero in {value!r}") from None
    except (ValueError, OverflowError) as e:
        raise BuildError(path, f"cannot evaluate {value!r}: {e}") from None
    return _finite(float(result), path, value)


def _finite(x: float, path: str, source: Any) -> float:
    if not math.isfinite(x):
        raise BuildError(path, f"{source!r} is not a finite number")
    return x


def _real(x: Any, path: str, source: str) -> float:
    # A negative base to a fractional power gives a complex number.
    if isinstance(x, complex):
        raise BuildError(path, f"{source!r} has no real value")
    return float(x)


def _walk(node: ast.AST, env: Mapping[str, float], path: str, source: str) -> float:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise BuildError(path, f"only numbers are allowed in {source!r}")
        # Floats only: integer ** stays exact and can grow without bound
        # (e.g. (9**60)**60), while float ** raises OverflowError at once.
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        raise BuildError(path, f"unknown name {node.id!r} in {source!r}")
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left = _walk(node.left, env, path, source)
        right = _walk(node.right, env, path, source)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise BuildError(path, f"exponent too large in {source!r}")
        return _real(_BINOPS[type(node.op)](left, right), path, source)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_walk(node.operand, env, path, source))
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in _FUNCS
            and not node.keywords
            and node.args
        ):
            args = [_walk(a, env, path, source) for a in node.args]
            return _real(_FUNCS[node.func.id](*args), path, source)
        raise BuildError(path, f"unsupported call in {source!r}")
    raise BuildError(path, f"unsupported syntax in {source!r}")


def evaluate_params(params: Mapping[str, Any], path: str = "params") -> Dict[str, float]:
    """Resolve the `params` dict in order; each may use the ones before it."""
    env: Dict[str, float] = {}
    for name, value in params.items():
        if not isinstance(name, str) or not name.isidentifier() or name in _CONSTANTS:
            raise BuildError(f"{path}.{name}", "param names must be plain identifiers")
        env[name] = evaluate(value, env, f"{path}.{name}")
    return env
