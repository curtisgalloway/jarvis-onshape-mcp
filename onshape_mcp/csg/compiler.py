"""Compile a build_part CSG tree into one FeatureScript custom feature.

Pure: tree in, FS source and an op-index -> node-path map out. No network.

Every node becomes straight-line FS inside its own `try { } catch` block;
the catch rethrows with `bp@<node path>@ ` in front of the message, so a
failure in Onshape's regen maps back to the node. Operation ids are
`id + "n<index>"` (plus a letter for nodes that emit several operations);
`op_paths` maps each index to its node path as a second route to the node.

Adding a node type is one handler function plus one `register` call (see
`NODE_TYPES`); the handler receives a `Node` and the `Ctx` and returns either
a FS query expression string (3D result) or a list of 2D shapes.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .errors import BuildError
from .expr import evaluate, evaluate_params

# A 2D shape handed from a shape node to `extrude`: a tagged tuple.
Shape2D = Tuple[Any, ...]
Result = Union[str, List[Shape2D]]

_MISSING = object()
_MAX_INSTANCES = 1000
_THROUGH_DEPTH_MM = 1000.0
EDGE_SELECTORS = ("all", "vertical", "top", "bottom", "top_outer", "bottom_outer")


# ---- formatting helpers ----------------------------------------------------


def fnum(x: float) -> str:
    """A plain FS number literal (no exponent), parenthesized if negative."""
    text = f"{x:.9f}".rstrip("0").rstrip(".")
    if text in ("-0", ""):
        text = "0"
    return f"({text})" if text.startswith("-") else text


def mm(x: float) -> str:
    return f"{fnum(x)} * millimeter"


def vec3(x: float, y: float, z: float) -> str:
    return f"vector({fnum(x)}, {fnum(y)}, {fnum(z)}) * millimeter"


def vec2(x: float, y: float) -> str:
    return f"vector({fnum(x)}, {fnum(y)}) * millimeter"


def fs_string(text: str) -> str:
    """A FS string literal."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


# ---- node model ------------------------------------------------------------


@dataclass
class Node:
    type: str
    body: Any
    path: str
    id: Optional[str] = None

    def fields(self) -> Dict[str, Any]:
        if not isinstance(self.body, dict):
            raise BuildError(self.path, f"{self.type} takes an object of fields")
        return self.body


@dataclass
class NodeType:
    name: str
    dim: str  # "3d" or "2d"
    fn: Callable[["Ctx", Node], Result]
    # Allowed field names for object-bodied nodes; None for list-bodied ones.
    fields: Optional[frozenset] = None


NODE_TYPES: Dict[str, NodeType] = {}


def register(
    name: str, dim: str = "3d", fields: Optional[Sequence[str]] = None
) -> Callable[[Callable[["Ctx", Node], Result]], Callable[["Ctx", Node], Result]]:
    """Register a handler for a node type (decorator)."""

    def deco(fn: Callable[["Ctx", Node], Result]) -> Callable[["Ctx", Node], Result]:
        NODE_TYPES[name] = NodeType(name, dim, fn, frozenset(fields) if fields is not None else None)
        return fn

    return deco


@dataclass
class Compiled:
    source: str
    feature_type: str
    op_paths: Dict[int, str]
    part_names: List[str]
    fs_version: str
    # Paths of `difference` nodes: an INFO status from Onshape usually means
    # one of them subtracted nothing.
    diff_paths: List[str] = field(default_factory=list)
    # A single FS lambda that runs the same body against a Part Studio's
    # context (via /featurescript) and returns the first error message.
    eval_script: str = ""


class Ctx:
    """Compilation state shared by all handlers."""

    def __init__(self, env: Mapping[str, float]):
        self.env = dict(env)
        self.out: List[str] = []
        self.op_paths: Dict[int, str] = {}
        self.diff_paths: List[str] = []
        self._counter = itertools.count(1)

    # -- field access --

    def ev(self, node: Node, label: str, value: Any) -> float:
        """Evaluate one numeric field; errors point at the node, naming the field."""
        try:
            return evaluate(value, self.env, node.path)
        except BuildError as e:
            raise BuildError(node.path, f"{label}: {e.message}") from None

    def num(
        self,
        node: Node,
        key: str,
        default: Any = _MISSING,
        *,
        positive: bool = False,
        nonneg: bool = False,
    ) -> float:
        fields = node.fields()
        if key not in fields:
            if default is _MISSING:
                raise BuildError(node.path, f"missing field {key!r}")
            return float(default)
        val = self.ev(node, key, fields[key])
        if positive and not val > 0:
            raise BuildError(node.path, f"{key} must be greater than 0, got {val:g}")
        if nonneg and val < 0:
            raise BuildError(node.path, f"{key} must not be negative, got {val:g}")
        return val

    def vec(
        self,
        node: Node,
        key: str,
        n: int,
        default: Any = _MISSING,
        *,
        positive: bool = False,
    ) -> List[float]:
        fields = node.fields()
        if key not in fields:
            if default is _MISSING:
                raise BuildError(node.path, f"missing field {key!r}")
            return [float(v) for v in default]
        raw = fields[key]
        if not isinstance(raw, (list, tuple)) or len(raw) != n:
            raise BuildError(node.path, f"{key} must be a list of {n} numbers")
        vals = [self.ev(node, f"{key}[{i}]", v) for i, v in enumerate(raw)]
        if positive and not all(v > 0 for v in vals):
            raise BuildError(node.path, f"every component of {key} must be greater than 0")
        return vals

    def flag(self, node: Node, key: str, default: bool = False) -> bool:
        fields = node.fields()
        if key not in fields:
            return default
        val = fields[key]
        if not isinstance(val, bool):
            raise BuildError(node.path, f"{key} must be true or false")
        return val

    def radius(self, node: Node, rkey: str = "r", dkey: str = "d", *, required: bool = True):
        """Radius from `r` or `d` (diameter); None if neither and not required."""
        fields = node.fields()
        if rkey in fields and dkey in fields:
            raise BuildError(node.path, f"give {rkey} or {dkey}, not both")
        if rkey in fields:
            return self.num(node, rkey, positive=True)
        if dkey in fields:
            return self.num(node, dkey, positive=True) / 2
        if required:
            raise BuildError(node.path, f"missing field {rkey!r} (or {dkey!r})")
        return None

    def selector(self, node: Node) -> str:
        sel = node.fields().get("edges", "all")
        if sel not in EDGE_SELECTORS:
            raise BuildError(node.path, f"edges must be one of {', '.join(EDGE_SELECTORS)}")
        return sel

    # -- ids and emission --

    def new_op(self, node: Node) -> int:
        idx = next(self._counter)
        self.op_paths[idx] = node.path
        return idx

    @staticmethod
    def oid(idx: int, suffix: str = "") -> str:
        return f'id + "n{idx}{suffix}"'

    def emit(self, node: Node, lines: Sequence[str]) -> None:
        self.out.append("{")
        self.out.append("try")
        self.out.append("{")
        self.out.extend("    " + ln for ln in lines)
        self.out.append("}")
        self.out.append(f"catch (e) {{ bpFail({fs_string(node.path)}, e); }}")
        self.out.append("}")

    # -- children --

    def parse_node(self, raw: Any, prefix: str) -> Node:
        if not isinstance(raw, dict):
            raise BuildError(prefix.rstrip("/") or "parts", "a node must be an object")
        keys = [k for k in raw if k not in ("id", "_path")]
        if len(keys) != 1:
            raise BuildError(
                prefix.rstrip("/") or "parts",
                f"a node has exactly one type key, got {sorted(keys) or 'none'}",
            )
        ntype = keys[0]
        node_id = raw.get("id")
        if node_id is not None and not isinstance(node_id, str):
            raise BuildError(f"{prefix}{ntype}", "id must be a string")
        path = f"{prefix}{ntype}" + (f"#{node_id}" if node_id else "")
        if isinstance(raw.get("_path"), str):
            # Set by generators (the enclosure) so a generated node reports
            # the user's field, e.g. `parts.case/enclosure/cutouts[0]`.
            path = raw["_path"]
        if ntype not in NODE_TYPES:
            raise BuildError(path, f"unknown node type {ntype!r}; known: {', '.join(sorted(NODE_TYPES))}")
        return Node(ntype, raw[ntype], path, node_id)

    def _children(self, value: Any, node: Node, expect: str) -> List[Result]:
        """Compile one child or a list of children under `node`."""
        if isinstance(value, list):
            if not value:
                raise BuildError(node.path, "empty child list")
            items = [(f"{node.path}[{i}]/", v) for i, v in enumerate(value)]
        else:
            items = [(f"{node.path}/", value)]
        return [self.compile(v, prefix, expect) for prefix, v in items]

    def solids(self, value: Any, node: Node) -> List[str]:
        return self._children(value, node, "3d")  # type: ignore[return-value]

    def solid(self, value: Any, node: Node) -> str:
        """One child (or a list, joined without merging) as a query expression."""
        qs = self.solids(value, node)
        return qs[0] if len(qs) == 1 else f"qUnion([{', '.join(qs)}])"

    def shapes(self, value: Any, node: Node) -> List[Shape2D]:
        out: List[Shape2D] = []
        for res in self._children(value, node, "2d"):
            out.extend(res)  # type: ignore[arg-type]
        return out

    def compile(self, raw: Any, prefix: str, expect: str) -> Result:
        node = self.parse_node(raw, prefix)
        spec = NODE_TYPES[node.type]
        if spec.dim != expect:
            where = "inside extrude" if spec.dim == "2d" else "as a 3D solid"
            raise BuildError(
                node.path,
                f"{node.type} is a {spec.dim.upper()} node; "
                + (f"it is only valid {where}" if spec.dim == "2d" else "extrude needs 2D shapes here"),
            )
        if spec.fields is not None:
            extra = sorted(set(node.fields()) - spec.fields)
            if extra:
                raise BuildError(node.path, f"unknown field(s) {extra}; allowed: {sorted(spec.fields)}")
        return spec.fn(self, node)


# ---- 3D primitives ---------------------------------------------------------


@register("box", fields=["size", "center"])
def _box(c: Ctx, n: Node) -> str:
    x, y, z = c.vec(n, "size", 3, positive=True)
    ox, oy, oz = (-x / 2, -y / 2, -z / 2) if c.flag(n, "center") else (0.0, 0.0, 0.0)
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"fCuboid(context, {c.oid(i)}, {{ \"corner1\" : {vec3(ox, oy, oz)}, "
            f"\"corner2\" : {vec3(ox + x, oy + y, oz + z)} }});"
        ],
    )
    return f"qCreatedBy({c.oid(i)}, EntityType.BODY)"


@register("rounded_box", fields=["size", "r", "edges", "center"])
def _rounded_box(c: Ctx, n: Node) -> str:
    x, y, z = c.vec(n, "size", 3, positive=True)
    r = c.num(n, "r", positive=True)
    sel = n.fields().get("edges", "vertical")
    if sel not in ("vertical", "all"):
        raise BuildError(n.path, "edges must be 'vertical' or 'all'")
    limit = min(x, y, z) if sel == "all" else min(x, y)
    if r >= limit / 2:
        raise BuildError(n.path, f"r={r:g} must be less than half of the smallest rounded dimension ({limit / 2:g})")
    ox, oy, oz = (-x / 2, -y / 2, -z / 2) if c.flag(n, "center") else (0.0, 0.0, 0.0)
    i = c.new_op(n)
    q = f"qCreatedBy({c.oid(i)}, EntityType.BODY)"
    c.emit(
        n,
        [
            f"fCuboid(context, {c.oid(i)}, {{ \"corner1\" : {vec3(ox, oy, oz)}, "
            f"\"corner2\" : {vec3(ox + x, oy + y, oz + z)} }});",
            f"opFillet(context, {c.oid(i, 'f')}, {{ \"entities\" : bpEdges(context, {q}, {fs_string(sel)}), "
            f"\"radius\" : {mm(r)} }});",
        ],
    )
    return q


@register("cylinder", fields=["h", "r", "d", "r2", "d2", "center"])
def _cylinder(c: Ctx, n: Node) -> str:
    h = c.num(n, "h", positive=True)
    r1 = c.radius(n)
    r2 = c.radius(n, "r2", "d2", required=False)
    z0 = -h / 2 if c.flag(n, "center") else 0.0
    i = c.new_op(n)
    if r2 is None or abs(r2 - r1) < 1e-9:
        line = (
            f"fCylinder(context, {c.oid(i)}, {{ \"bottomCenter\" : {vec3(0, 0, z0)}, "
            f"\"topCenter\" : {vec3(0, 0, z0 + h)}, \"radius\" : {mm(r1)} }});"
        )
    else:
        line = (
            f"fCone(context, {c.oid(i)}, {{ \"bottomCenter\" : {vec3(0, 0, z0)}, "
            f"\"topCenter\" : {vec3(0, 0, z0 + h)}, \"bottomRadius\" : {mm(r1)}, "
            f"\"topRadius\" : {mm(r2)} }});"
        )
    c.emit(n, [line])
    return f"qCreatedBy({c.oid(i)}, EntityType.BODY)"


@register("sphere", fields=["r", "d"])
def _sphere(c: Ctx, n: Node) -> str:
    r = c.radius(n)
    i = c.new_op(n)
    c.emit(n, [f"fSphere(context, {c.oid(i)}, {{ \"radius\" : {mm(r)} }});"])
    return f"qCreatedBy({c.oid(i)}, EntityType.BODY)"


# ---- 2D shapes and extrude -------------------------------------------------


def _at(c: Ctx, n: Node) -> Tuple[float, float]:
    ax, ay = c.vec(n, "at", 2, default=[0, 0])
    return ax, ay


@register("rect", dim="2d", fields=["size", "center", "at"])
def _rect(c: Ctx, n: Node) -> List[Shape2D]:
    x, y = c.vec(n, "size", 2, positive=True)
    ax, ay = _at(c, n)
    ox, oy = (-x / 2, -y / 2) if c.flag(n, "center") else (0.0, 0.0)
    return [("rect", ax + ox, ay + oy, ax + ox + x, ay + oy + y)]


@register("rounded_rect", dim="2d", fields=["size", "r", "center", "at"])
def _rounded_rect(c: Ctx, n: Node) -> List[Shape2D]:
    x, y = c.vec(n, "size", 2, positive=True)
    r = c.num(n, "r", positive=True)
    if r >= min(x, y) / 2:
        raise BuildError(n.path, f"r={r:g} must be less than half of the smaller side ({min(x, y) / 2:g})")
    ax, ay = _at(c, n)
    ox, oy = (-x / 2, -y / 2) if c.flag(n, "center") else (0.0, 0.0)
    return [("rrect", ax + ox, ay + oy, ax + ox + x, ay + oy + y, r)]


@register("circle", dim="2d", fields=["r", "d", "at"])
def _circle(c: Ctx, n: Node) -> List[Shape2D]:
    r = c.radius(n)
    ax, ay = _at(c, n)
    return [("circle", ax, ay, r)]


@register("polygon", dim="2d", fields=["points"])
def _polygon(c: Ctx, n: Node) -> List[Shape2D]:
    raw = n.fields().get("points")
    if not isinstance(raw, list) or len(raw) < 3:
        raise BuildError(n.path, "points must be a list of at least 3 [x, y] pairs")
    pts = []
    for i, p in enumerate(raw):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise BuildError(n.path, f"points[{i}] must be an [x, y] pair")
        pts.append(
            (
                c.ev(n, f"points[{i}][0]", p[0]),
                c.ev(n, f"points[{i}][1]", p[1]),
            )
        )
    return [("poly", tuple(pts))]


def _arc_mid(cx: float, cy: float, r: float, deg: float) -> Tuple[float, float]:
    return cx + r * math.cos(math.radians(deg)), cy + r * math.sin(math.radians(deg))


def _sketch_lines(shapes: Sequence[Shape2D]) -> List[str]:
    lines: List[str] = []
    for k, s in enumerate(shapes):
        wid = fs_string(f"s{k}")
        kind = s[0]
        if kind == "rect":
            _, x0, y0, x1, y1 = s
            lines.append(
                f"skRectangle(sk, {wid}, {{ \"firstCorner\" : {vec2(x0, y0)}, "
                f"\"secondCorner\" : {vec2(x1, y1)} }});"
            )
        elif kind == "circle":
            _, cx, cy, r = s
            lines.append(f"skCircle(sk, {wid}, {{ \"center\" : {vec2(cx, cy)}, \"radius\" : {mm(r)} }});")
        elif kind == "poly":
            pts = list(s[1]) + [s[1][0]]
            lines.append(
                f"skPolyline(sk, {wid}, {{ \"points\" : [{', '.join(vec2(*p) for p in pts)}] }});"
            )
        elif kind == "rrect":
            _, x0, y0, x1, y1, r = s
            # Four straight sides and four corner arcs, counterclockwise from
            # the bottom side. Each arc is given by start, midpoint, end.
            corners = [
                ((x1 - r, y0 + r), 270),  # bottom-right
                ((x1 - r, y1 - r), 0),  # top-right
                ((x0 + r, y1 - r), 90),  # top-left
                ((x0 + r, y0 + r), 180),  # bottom-left
            ]
            sides = [
                ((x0 + r, y0), (x1 - r, y0)),
                ((x1, y0 + r), (x1, y1 - r)),
                ((x1 - r, y1), (x0 + r, y1)),
                ((x0, y1 - r), (x0, y0 + r)),
            ]
            for j, ((a, b), ((cx, cy), a0)) in enumerate(zip(sides, corners)):
                lines.append(
                    f"skLineSegment(sk, {fs_string(f's{k}l{j}')}, {{ \"start\" : {vec2(*a)}, \"end\" : {vec2(*b)} }});"
                )
                start = _arc_mid(cx, cy, r, a0)
                mid = _arc_mid(cx, cy, r, a0 + 45)
                end = _arc_mid(cx, cy, r, a0 + 90)
                lines.append(
                    f"skArc(sk, {fs_string(f's{k}a{j}')}, {{ \"start\" : {vec2(*start)}, "
                    f"\"mid\" : {vec2(*mid)}, \"end\" : {vec2(*end)} }});"
                )
    return lines


@register("extrude", fields=["h", "child", "center"])
def _extrude(c: Ctx, n: Node) -> str:
    h = c.num(n, "h", positive=True)
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    shapes = c.shapes(f["child"], n)
    z0 = -h / 2 if c.flag(n, "center") else 0.0
    i = c.new_op(n)
    sk_id = c.oid(i, "s")
    c.emit(
        n,
        [
            f"var sk = newSketchOnPlane(context, {sk_id}, {{ \"sketchPlane\" : "
            f"plane({vec3(0, 0, z0)}, vector(0, 0, 1), vector(1, 0, 0)) }});",
            *_sketch_lines(shapes),
            "skSolve(sk);",
            f"opExtrude(context, {c.oid(i)}, {{ \"entities\" : qSketchRegion({sk_id}), "
            f"\"direction\" : vector(0, 0, 1), \"endBound\" : BoundingType.BLIND, "
            f"\"endDepth\" : {mm(h)} }});",
            f"opDeleteBodies(context, {c.oid(i, 'd')}, {{ \"entities\" : qCreatedBy({sk_id}, EntityType.BODY) }});",
        ],
    )
    return f"qCreatedBy({c.oid(i)}, EntityType.BODY)"


# ---- transforms ------------------------------------------------------------


def _axis_rot(axis: str, deg: float) -> str:
    d = {"x": "1, 0, 0", "y": "0, 1, 0", "z": "0, 0, 1"}[axis]
    return f"rotationAround(line(vector(0, 0, 0) * meter, vector({d})), {fnum(deg)} * degree)"


@register("translate", fields=["v", "child"])
def _translate(c: Ctx, n: Node) -> str:
    v = c.vec(n, "v", 3)
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    i = c.new_op(n)
    c.emit(
        n,
        [f"opTransform(context, {c.oid(i)}, {{ \"bodies\" : {q}, \"transform\" : transform({vec3(*v)}) }});"],
    )
    return q


@register("rotate", fields=["a", "child"])
def _rotate(c: Ctx, n: Node) -> str:
    ax, ay, az = c.vec(n, "a", 3)
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    i = c.new_op(n)
    # OpenSCAD order: X first, then Y, then Z. FS composes right to left.
    tr = f"{_axis_rot('z', az)} * {_axis_rot('y', ay)} * {_axis_rot('x', ax)}"
    c.emit(n, [f"opTransform(context, {c.oid(i)}, {{ \"bodies\" : {q}, \"transform\" : {tr} }});"])
    return q


@register("mirror", fields=["normal", "child", "keep"])
def _mirror(c: Ctx, n: Node) -> str:
    nx, ny, nz = c.vec(n, "normal", 3)
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length < 1e-9:
        raise BuildError(n.path, "normal must not be the zero vector")
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    keep = c.flag(n, "keep")
    i = c.new_op(n)
    tr = (
        f"mirrorAcross(plane(vector(0, 0, 0) * meter, "
        f"vector({fnum(nx / length)}, {fnum(ny / length)}, {fnum(nz / length)})))"
    )
    lines = [
        f"opPattern(context, {c.oid(i)}, {{ \"entities\" : {q}, \"transforms\" : [{tr}], "
        f"\"instanceNames\" : [\"m\"] }});"
    ]
    copy = f"qCreatedBy({c.oid(i)}, EntityType.BODY)"
    if not keep:
        lines.append(f"opDeleteBodies(context, {c.oid(i, 'd')}, {{ \"entities\" : {q} }});")
        c.emit(n, lines)
        return copy
    c.emit(n, lines)
    return f"qUnion([{q}, {copy}])"


# ---- booleans --------------------------------------------------------------


@register("union", fields=None)
def _union(c: Ctx, n: Node) -> str:
    if not isinstance(n.body, list):
        raise BuildError(n.path, "union takes a list of nodes")
    qs = c.solids(n.body, n)
    if len(qs) == 1:
        return qs[0]
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opBoolean(context, {c.oid(i)}, {{ \"tools\" : qUnion([{', '.join(qs)}]), "
            f"\"operationType\" : BooleanOperationType.UNION }});"
        ],
    )
    return f"qUnion([{', '.join(qs)}])"


@register("difference", fields=None)
def _difference(c: Ctx, n: Node) -> str:
    if not isinstance(n.body, list) or len(n.body) < 2:
        raise BuildError(n.path, "difference takes a list: [first, subtract, ...]")
    qs = c.solids(n.body, n)
    first, rest = qs[0], qs[1:]
    c.diff_paths.append(n.path)
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"const before = evVolume(context, {{ \"entities\" : {first} }});",
            f"opBoolean(context, {c.oid(i)}, {{ \"targets\" : {first}, \"tools\" : qUnion([{', '.join(rest)}]), "
            f"\"operationType\" : BooleanOperationType.SUBTRACTION }});",
            f"if (abs(evVolume(context, {{ \"entities\" : {first} }}) - before) < 1e-6 * before)",
            f"    reportFeatureInfo(context, id, {fs_string('bp@' + n.path + '@ subtracted solids do not touch the first solid; nothing was removed')});",
        ],
    )
    return first


@register("intersection", fields=None)
def _intersection(c: Ctx, n: Node) -> str:
    if not isinstance(n.body, list) or len(n.body) < 2:
        raise BuildError(n.path, "intersection takes a list of at least two nodes")
    qs = c.solids(n.body, n)
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opBoolean(context, {c.oid(i)}, {{ \"tools\" : qUnion([{', '.join(qs)}]), "
            f"\"operationType\" : BooleanOperationType.INTERSECTION }});"
        ],
    )
    return f"qUnion([{', '.join(qs)}, qCreatedBy({c.oid(i)}, EntityType.BODY)])"


# ---- edge finishing --------------------------------------------------------


@register("fillet", fields=["r", "edges", "child"])
def _fillet(c: Ctx, n: Node) -> str:
    r = c.num(n, "r", positive=True)
    sel = c.selector(n)
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opFillet(context, {c.oid(i)}, {{ \"entities\" : bpEdges(context, {q}, {fs_string(sel)}), "
            f"\"radius\" : {mm(r)} }});"
        ],
    )
    return q


@register("chamfer", fields=["d", "edges", "child"])
def _chamfer(c: Ctx, n: Node) -> str:
    d = c.num(n, "d", positive=True)
    sel = c.selector(n)
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opChamfer(context, {c.oid(i)}, {{ \"entities\" : bpEdges(context, {q}, {fs_string(sel)}), "
            f"\"chamferType\" : ChamferType.EQUAL_OFFSETS, \"width\" : {mm(d)} }});"
        ],
    )
    return q


# ---- patterns --------------------------------------------------------------


def _count(c: Ctx, n: Node, key: str, default: float) -> int:
    val = c.num(n, key, default)
    if val != int(val) or val < 1:
        raise BuildError(n.path, f"{key} must be a whole number of at least 1, got {val:g}")
    return int(val)


@register("grid", fields=["count", "step", "child"])
def _grid(c: Ctx, n: Node) -> str:
    f = n.fields()
    raw = f.get("count")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        raise BuildError(n.path, "count must be a list of 1 to 3 whole numbers")
    counts = []
    for k, v in enumerate(raw):
        val = c.ev(n, f"count[{k}]", v)
        if val != int(val) or val < 1:
            raise BuildError(n.path, f"count[{k}] must be a whole number of at least 1")
        counts.append(int(val))
    counts += [1] * (3 - len(counts))
    raw_step = f.get("step")
    if not isinstance(raw_step, list) or not 1 <= len(raw_step) <= 3:
        raise BuildError(n.path, "step must be a list of 1 to 3 numbers")
    step = [c.ev(n, f"step[{k}]", v) for k, v in enumerate(raw_step)]
    step += [0.0] * (3 - len(step))
    for axis in range(3):
        if counts[axis] > 1 and step[axis] == 0:
            raise BuildError(n.path, f"step[{axis}] must not be 0 when count[{axis}] > 1")
    total = counts[0] * counts[1] * counts[2]
    if total > _MAX_INSTANCES:
        raise BuildError(n.path, f"grid has {total} instances; the limit is {_MAX_INSTANCES}")
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    transforms, names = [], []
    for ix in range(counts[0]):
        for iy in range(counts[1]):
            for iz in range(counts[2]):
                if (ix, iy, iz) == (0, 0, 0):
                    continue
                transforms.append(f"transform({vec3(ix * step[0], iy * step[1], iz * step[2])})")
                names.append(fs_string(f"g{ix}_{iy}_{iz}"))
    if not transforms:
        return q
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opPattern(context, {c.oid(i)}, {{ \"entities\" : {q}, \"transforms\" : [{', '.join(transforms)}], "
            f"\"instanceNames\" : [{', '.join(names)}] }});"
        ],
    )
    return f"qUnion([{q}, qCreatedBy({c.oid(i)}, EntityType.BODY)])"


@register("circular", fields=["count", "angle", "child"])
def _circular(c: Ctx, n: Node) -> str:
    count = _count(c, n, "count", _MISSING)  # type: ignore[arg-type]
    angle = c.num(n, "angle", 360)
    if count > _MAX_INSTANCES:
        raise BuildError(n.path, f"count {count} exceeds the limit {_MAX_INSTANCES}")
    f = n.fields()
    if "child" not in f:
        raise BuildError(n.path, "missing field 'child'")
    q = c.solid(f["child"], n)
    if count == 1:
        return q
    # A full turn spaces instances evenly around; a partial sweep puts the
    # last instance at the end angle.
    step = angle / count if abs(abs(angle) - 360) < 1e-9 else angle / (count - 1)
    transforms = [_axis_rot("z", step * k) for k in range(1, count)]
    names = [fs_string(f"c{k}") for k in range(1, count)]
    i = c.new_op(n)
    c.emit(
        n,
        [
            f"opPattern(context, {c.oid(i)}, {{ \"entities\" : {q}, \"transforms\" : [{', '.join(transforms)}], "
            f"\"instanceNames\" : [{', '.join(names)}] }});"
        ],
    )
    return f"qUnion([{q}, qCreatedBy({c.oid(i)}, EntityType.BODY)])"


# ---- holes -----------------------------------------------------------------


@register("hole", fields=["d", "depth", "cbore_d", "cbore_depth", "csink_d"])
def _hole(c: Ctx, n: Node) -> str:
    d = c.num(n, "d", positive=True)
    f = n.fields()
    depth = c.num(n, "depth", positive=True) if "depth" in f else _THROUGH_DEPTH_MM
    has_cb = "cbore_d" in f or "cbore_depth" in f
    has_cs = "csink_d" in f
    if has_cb and has_cs:
        raise BuildError(n.path, "give a counterbore or a countersink, not both")
    i = c.new_op(n)
    q = f"qCreatedBy({c.oid(i)}, EntityType.BODY)"
    lines = [
        f"fCylinder(context, {c.oid(i)}, {{ \"bottomCenter\" : {vec3(0, 0, -depth)}, "
        f"\"topCenter\" : {vec3(0, 0, 0)}, \"radius\" : {mm(d / 2)} }});"
    ]
    extra = None
    if has_cb:
        if "cbore_d" not in f or "cbore_depth" not in f:
            raise BuildError(n.path, "a counterbore needs both cbore_d and cbore_depth")
        cb_d = c.num(n, "cbore_d", positive=True)
        cb_h = c.num(n, "cbore_depth", positive=True)
        if cb_d <= d:
            raise BuildError(n.path, "cbore_d must be larger than d")
        if cb_h >= depth:
            raise BuildError(n.path, "cbore_depth must be less than depth")
        lines.append(
            f"fCylinder(context, {c.oid(i, 'b')}, {{ \"bottomCenter\" : {vec3(0, 0, -cb_h)}, "
            f"\"topCenter\" : {vec3(0, 0, 0)}, \"radius\" : {mm(cb_d / 2)} }});"
        )
        extra = c.oid(i, "b")
    elif has_cs:
        cs_d = c.num(n, "csink_d", positive=True)
        if cs_d <= d:
            raise BuildError(n.path, "csink_d must be larger than d")
        cone_h = (cs_d - d) / 2  # 90 degree included angle
        if cone_h >= depth:
            raise BuildError(n.path, "depth is too shallow for the countersink")
        lines.append(
            f"fCone(context, {c.oid(i, 'b')}, {{ \"bottomCenter\" : {vec3(0, 0, -cone_h)}, "
            f"\"topCenter\" : {vec3(0, 0, 0)}, \"bottomRadius\" : {mm(d / 2)}, \"topRadius\" : {mm(cs_d / 2)} }});"
        )
        extra = c.oid(i, "b")
    if extra:
        lines.append(
            f"opBoolean(context, {c.oid(i, 'u')}, {{ \"tools\" : qUnion([{q}, qCreatedBy({extra}, EntityType.BODY)]), "
            f"\"operationType\" : BooleanOperationType.UNION }});"
        )
        q = f"qUnion([{q}, qCreatedBy({extra}, EntityType.BODY)])"
    c.emit(n, lines)
    return q


# ---- enclosure -------------------------------------------------------------

_FACES = ("+X", "-X", "+Y", "-Y", "top", "bottom")
# Rotation about Z that, after a 90 degree turn about X, points the local Z
# axis out of the face with local X to the right as seen from outside.
_FACE_YAW = {"+X": 90, "+Y": 180, "-X": 270, "-Y": 0}
_FACE_NORMAL = {"+X": (1, 0), "-X": (-1, 0), "+Y": (0, 1), "-Y": (0, -1)}
_FACE_RIGHT = {"+X": (0, 1), "-X": (0, -1), "+Y": (-1, 0), "-Y": (1, 0)}
_ENCLOSURE_FIELDS = frozenset(
    ["inner", "outer", "wall", "floor", "lid", "r", "split", "layout", "standoffs", "cutouts", "extra"]
)
_PRINT_GAP_MM = 5.0
_PLUNGE_MM = 0.5  # a cutout tool starts this far inside the cavity


@register("enclosure", fields=sorted(_ENCLOSURE_FIELDS))
def _enclosure_nested(c: Ctx, n: Node) -> str:
    raise BuildError(
        n.path, "enclosure is only valid at the top level of parts (it makes its own parts)"
    )


def _check_keys(n: Node, allowed: Sequence[str]) -> None:
    extra = sorted(set(n.fields()) - set(allowed))
    if extra:
        raise BuildError(n.path, f"unknown field(s) {extra}; allowed: {sorted(allowed)}")


def _item_nodes(n: Node, key: str) -> List[Node]:
    raw = n.fields().get(key, [])
    if not isinstance(raw, list):
        raise BuildError(n.path, f"{key} must be a list")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise BuildError(f"{n.path}/{key}[{i}]", "must be an object")
        out.append(Node(key, item, f"{n.path}/{key}[{i}]"))
    return out


def _profile(sx: float, sy: float, rad: float) -> Dict[str, Any]:
    """A centered rectangle, rounded when `rad` > 0."""
    if rad > 1e-9:
        return {"rounded_rect": {"size": [sx, sy], "r": rad, "center": True}}
    return {"rect": {"size": [sx, sy], "center": True}}


def _slab(sx: float, sy: float, rad: float, z0: float, z1: float) -> Dict[str, Any]:
    ext = {"extrude": {"h": z1 - z0, "child": _profile(sx, sy, rad)}}
    return ext if z0 == 0 else {"translate": {"v": [0, 0, z0], "child": ext}}


def _placed(path: str, v: Sequence[float], child: Dict[str, Any]) -> Dict[str, Any]:
    return {"translate": {"v": list(v), "child": child}, "_path": path}


def _cutout_spec(c: Ctx, cn: Node, dims: Dict[str, float]) -> Dict[str, Any]:
    """Validate one cutout and return the numbers needed to build its tool."""
    f = cn.fields()
    _check_keys(cn, ["face", "shape", "size", "d", "r", "pos", "z"])
    face = f.get("face")
    if face not in _FACES:
        raise BuildError(cn.path, f"face must be one of {', '.join(_FACES)}, got {face!r}")
    shape = f.get("shape", "rect")
    if shape not in ("rect", "rounded_rect", "circle"):
        raise BuildError(cn.path, "shape must be rect, rounded_rect or circle")
    if shape == "circle":
        if "size" in f:
            raise BuildError(cn.path, "a circle cutout takes d, not size")
        d = c.num(cn, "d", positive=True)
        w = h = d
    else:
        w, h = c.vec(cn, "size", 2, positive=True)
    r = 0.0
    if shape == "rounded_rect":
        r = c.num(cn, "r", positive=True)
        if r >= min(w, h) / 2:
            raise BuildError(cn.path, f"r={r:g} must be less than half of the smaller side ({min(w, h) / 2:g})")
    spec: Dict[str, Any] = {"face": face, "shape": shape, "w": w, "h": h, "r": r}
    if face in _FACE_YAW:
        pos = c.num(cn, "pos", 0)
        zc = c.num(cn, "z")
        span = dims["iy"] if face in ("+X", "-X") else dims["ix"]
        if abs(pos) + w / 2 > span / 2 + 1e-9:
            raise BuildError(cn.path, f"cutout is wider than the {face} wall (cavity span {span:g})")
        if zc - h / 2 < -1e-9 or zc + h / 2 > dims["H"] + 1e-9:
            raise BuildError(cn.path, f"cutout z range {zc - h / 2:g}..{zc + h / 2:g} is outside the enclosure (0..{dims['H']:g})")
        spec.update(pos=pos, zc=zc)
    else:
        if "z" in f:
            raise BuildError(cn.path, f"z does not apply to a {face} cutout")
        raw = f.get("pos", [0, 0])
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw == 0:
            raw = [0, 0]
        if not isinstance(raw, list) or len(raw) != 2:
            raise BuildError(cn.path, f"pos for a {face} cutout must be an [x, y] pair")
        px, py = [c.ev(cn, f"pos[{i}]", v) for i, v in enumerate(raw)]
        if abs(px) + w / 2 > dims["ix"] / 2 + 1e-9 or abs(py) + h / 2 > dims["iy"] / 2 + 1e-9:
            raise BuildError(cn.path, f"cutout does not fit inside the cavity outline of the {face} face")
        if face == "top" and not dims["lid"]:
            raise BuildError(cn.path, "a top cutout needs a split (there is no lid)")
        spec.update(px=px, py=py)
    return spec


def _cutout_tool(path: str, dims: Dict[str, float], spec: Dict[str, Any]) -> Dict[str, Any]:
    """The solid to subtract for one cutout, in the assembled frame."""
    w, h, r = spec["w"], spec["h"], spec["r"]
    if spec["shape"] == "circle":
        shape: Dict[str, Any] = {"circle": {"d": w}}
    elif spec["shape"] == "rounded_rect":
        shape = {"rounded_rect": {"size": [w, h], "r": r, "center": True}}
    else:
        shape = {"rect": {"size": [w, h], "center": True}}
    face = spec["face"]
    if face in _FACE_YAW:
        nx, ny = _FACE_NORMAL[face]
        rx, ry = _FACE_RIGHT[face]
        half = (dims["ix"] if nx else dims["iy"]) / 2
        depth = dims["wall"] + _PLUNGE_MM + 1.0
        start = half - _PLUNGE_MM
        pos = spec["pos"]
        tool = {
            "rotate": {"a": [90, 0, _FACE_YAW[face]], "child": {"extrude": {"h": depth, "child": shape}}}
        }
        return _placed(path, [nx * start + rx * pos, ny * start + ry * pos, spec["zc"]], tool)
    shape[next(iter(shape))]["at"] = [spec["px"], spec["py"]]
    if face == "top":
        z0, h3 = dims["H"] - dims["lt"] - _PLUNGE_MM, dims["lt"] + _PLUNGE_MM + 1.0
    else:
        z0, h3 = -1.0, dims["floor"] + _PLUNGE_MM + 1.0
    return _placed(path, [0, 0, z0], {"extrude": {"h": h3, "child": shape}})


def _expand_enclosure(c: Ctx, key: str, raw: Any) -> List[Tuple[str, str, Any]]:
    """Expand an `enclosure` into plain CSG trees: (part name, node path, tree)."""
    path = f"parts.{key}/enclosure"
    n = Node("enclosure", raw["enclosure"], path)
    f = n.fields()
    _check_keys(n, sorted(_ENCLOSURE_FIELDS))
    wall = c.num(n, "wall", positive=True)
    floor = c.num(n, "floor", positive=True)
    r = c.num(n, "r", 0, nonneg=True)
    if ("inner" in f) == ("outer" in f):
        raise BuildError(path, "give exactly one of inner or outer")

    split = None
    if "split" in f:
        split = Node("split", f["split"], f"{path}/split")
        _check_keys(split, ["lid_h", "lip_h", "clearance"])
    lt = c.num(n, "lid", floor, positive=True) if split else 0.0

    if "inner" in f:
        ix, iy, iz = c.vec(n, "inner", 3, positive=True)
    else:
        ox_, oy_, oz_ = c.vec(n, "outer", 3, positive=True)
        ix, iy, iz = ox_ - 2 * wall, oy_ - 2 * wall, oz_ - floor - lt
        if min(ix, iy, iz) <= 0:
            raise BuildError(path, "outer is too small for the wall, floor and lid thickness")
    ox, oy = ix + 2 * wall, iy + 2 * wall
    height = floor + iz + lt
    if r >= min(ox, oy) / 2:
        raise BuildError(path, f"r={r:g} must be less than half of the smaller outer side ({min(ox, oy) / 2:g})")

    def rad(k: float) -> float:
        return max(r - wall + k, 0.0)

    lid_h = lip_h = clearance = z_s = lip_t = 0.0
    if split:
        lid_h = c.num(split, "lid_h", positive=True)
        if lid_h >= height:
            raise BuildError(split.path, f"lid_h={lid_h:g} must be less than the enclosure height {height:g}")
        if lid_h <= lt:
            raise BuildError(split.path, f"lid_h={lid_h:g} must be greater than the lid thickness {lt:g}")
        lip_h = c.num(split, "lip_h", 0, nonneg=True)
        clearance = c.num(split, "clearance", 0.2, nonneg=True)
        if lip_h > 0:
            if clearance >= wall:
                raise BuildError(split.path, f"clearance={clearance:g} must be less than the wall thickness {wall:g}")
            if lip_h >= lid_h - lt:
                raise BuildError(split.path, f"lip_h={lip_h:g} must be less than the lid wall height {lid_h - lt:g}")
            lip_t = (wall - clearance) / 2
        z_s = height - lid_h
    elif "lid" in f:
        raise BuildError(path, "lid thickness needs a split")

    layout = f.get("layout", "print")
    if layout not in ("print", "assembled"):
        raise BuildError(path, "layout must be 'print' or 'assembled'")

    dims = {"ix": ix, "iy": iy, "H": height, "wall": wall, "floor": floor, "lt": lt, "lid": 1.0 if split else 0.0}

    standoffs = []
    for sn in _item_nodes(n, "standoffs"):
        _check_keys(sn, ["at", "h", "od", "hole_d"])
        ax, ay = c.vec(sn, "at", 2)
        sh = c.num(sn, "h", positive=True)
        od = c.num(sn, "od", positive=True)
        hole = c.num(sn, "hole_d", 0, nonneg=True)
        if abs(ax) + od / 2 > ix / 2 + 1e-9 or abs(ay) + od / 2 > iy / 2 + 1e-9:
            raise BuildError(sn.path, f"standoff at [{ax:g}, {ay:g}] with od {od:g} lies outside the cavity ({ix:g} x {iy:g})")
        if sh > iz:
            raise BuildError(sn.path, f"standoff h={sh:g} is taller than the cavity ({iz:g})")
        if hole >= od:
            raise BuildError(sn.path, "hole_d must be less than od")
        standoffs.append((sn.path, ax, ay, sh, od, hole))

    cutouts = [(cn.path, _cutout_spec(c, cn, dims)) for cn in _item_nodes(n, "cutouts")]

    extra = Node("extra", f.get("extra", {}), f"{path}/extra")
    _check_keys(extra, ["base", "lid", "base_subtract", "lid_subtract"])
    for k in ("lid", "lid_subtract"):
        if k in extra.fields() and not split:
            raise BuildError(extra.path, f"extra.{k} needs a split")

    def extras(k: str) -> List[Dict[str, Any]]:
        items = extra.fields().get(k, [])
        if not isinstance(items, list):
            raise BuildError(extra.path, f"{k} must be a list of nodes")
        out = []
        for i, it in enumerate(items):
            if isinstance(it, dict):
                keys = [t for t in it if t not in ("id", "_path")]
                tpath = f"{path}/extra.{k}[{i}]" + (f"/{keys[0]}" if len(keys) == 1 else "")
                it = dict(it, _path=tpath)
            out.append(it)
        return out

    top = z_s + lip_h if split else height
    # ---- base ----
    parts_union: List[Any] = [_slab(ox, oy, r, 0, z_s if split else height)]
    if split and lip_h > 0:
        parts_union.append(_slab(ix + 2 * lip_t, iy + 2 * lip_t, rad(lip_t), z_s, z_s + lip_h))
    body: Any = (
        {"union": parts_union} if len(parts_union) > 1 else parts_union[0]
    )
    body = {"difference": [body, _slab(ix, iy, rad(0), floor, top + 1.0)]}
    adds: List[Any] = []
    for spath, ax, ay, sh, od, hole in standoffs:
        adds.append(_placed(spath, [ax, ay, floor - 1.0], {"cylinder": {"h": sh + 1.0, "d": od}}))
    adds += extras("base")
    if adds:
        body = {"union": [body] + adds}
    subs: List[Any] = []
    for spath, ax, ay, sh, od, hole in standoffs:
        if hole > 0:
            subs.append(_placed(f"{spath}/hole", [ax, ay, floor + sh], {"hole": {"d": hole, "depth": sh}}))
    for cpath, spec in cutouts:
        if spec["face"] == "top":
            continue
        if spec["face"] in _FACE_YAW and split and spec["zc"] - spec["h"] / 2 >= top:
            continue
        subs.append(_cutout_tool(cpath, dims, spec))
    subs += extras("base_subtract")
    if subs:
        body = {"difference": [body] + subs}
    out: List[Tuple[str, str, Any]] = [(f"{key}_base", path, body)]
    if not split:
        return out

    # ---- lid (assembled frame: from z_s up to the top) ----
    lid: Any = {"difference": [_slab(ox, oy, r, z_s, height), _slab(ix, iy, rad(0), z_s - 1.0, height - lt)]}
    subs = []
    if lip_h > 0:
        off = lip_t + clearance
        subs.append(_slab(ix + 2 * off, iy + 2 * off, rad(off), z_s - 1.0, z_s + lip_h))
    for cpath, spec in cutouts:
        if spec["face"] == "bottom":
            continue
        if spec["face"] in _FACE_YAW and spec["zc"] + spec["h"] / 2 <= z_s:
            continue
        subs.append(_cutout_tool(cpath, dims, spec))
    subs += extras("lid_subtract")
    lid["difference"] += subs
    lid_extra = extras("lid")
    if lid_extra:
        lid = {"union": [lid] + lid_extra}
    if layout == "print":
        lid = {
            "translate": {
                "v": [ox + _PRINT_GAP_MM, 0, height],
                "child": {"rotate": {"a": [180, 0, 0], "child": lid}},
            },
            "_path": f"{path}/layout",
        }
    out.append((f"{key}_lid", path, lid))
    return out


# ---- top level -------------------------------------------------------------

_PRELUDE_HELPERS = r'''
function bpText(e) returns string
{
    var msg = try silent(e.customMessage);
    if (msg is string)
        return msg;
    msg = try silent(toString(e.message));
    if (msg == undefined)
        msg = try silent(toString(e));
    if (msg == undefined)
        msg = "unknown error";
    return msg;
}

function bpFail(path is string, e)
{
    if (e is map && e.bpPath != undefined)
        throw e;
    throw { "bpPath" : path, "bpMsg" : bpText(e) };
}

function bpDescribe(e) returns string
{
    if (e is map && e.bpPath != undefined)
        return "bp@" ~ e.bpPath ~ "@ " ~ e.bpMsg;
    return bpText(e);
}

function bpReport(context is Context, id is Id, e)
{
    const msg = bpDescribe(e);
    // Leave a tiny marker body whose name carries the message. Onshape
    // discards a feature's bodies when it ends in ERROR (and the message is
    // not readable through the API), but keeps them on a WARNING, so the
    // caller reads the marker from the part list, then deletes the feature.
    fCuboid(context, id + "bperr", { "corner1" : vector(0, 0, 0) * millimeter, "corner2" : vector(1, 1, 1) * millimeter });
    setProperty(context, { "entities" : qCreatedBy(id + "bperr", EntityType.BODY),
        "propertyType" : PropertyType.NAME, "value" : "bp-error " ~ msg });
    reportFeatureWarning(context, id, msg);
}

function bpEdges(context is Context, bodies is Query, sel is string) returns Query
{
    const allEdges = qOwnedByBody(bodies, EntityType.EDGE);
    if (sel == "all")
        return allEdges;
    if (sel == "vertical")
        return qParallelEdges(allEdges, vector(0, 0, 1));
    const wantTop = sel == "top" || sel == "top_outer";
    const bb = evBox3d(context, { "topology" : bodies });
    var z = bb.minCorner[2];
    if (wantTop)
        z = bb.maxCorner[2];
    const faces = qCoincidesWithPlane(qGeometry(qOwnedByBody(bodies, EntityType.FACE), GeometryType.PLANE),
        plane(vector(0 * meter, 0 * meter, z), vector(0, 0, 1)));
    const edges = qAdjacent(faces, AdjacencyType.EDGE, EntityType.EDGE);
    if (sel == "top" || sel == "bottom")
        return edges;
    // Outer loop only: seed with the edge reaching furthest in -X (always on
    // the outer boundary), then grow through shared vertices within the face.
    const candidates = evaluateQuery(context, edges);
    var seed = candidates[0];
    var bestX = evBox3d(context, { "topology" : seed }).minCorner[0];
    for (var cand in candidates)
    {
        const x = evBox3d(context, { "topology" : cand }).minCorner[0];
        if (x < bestX)
        {
            bestX = x;
            seed = cand;
        }
    }
    var loop = qUnion([seed]);
    var count = size(evaluateQuery(context, loop));
    for (var pass = 0; pass < 1000; pass += 1)
    {
        const grown = qUnion([loop, qIntersection([qVertexAdjacent(loop, EntityType.EDGE), edges])]);
        const grownCount = size(evaluateQuery(context, grown));
        if (grownCount == count)
            break;
        loop = grown;
        count = grownCount;
    }
    return loop;
}
'''


def feature_type_for(name: str) -> str:
    """A stable FS identifier for a build name."""
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")[:30] or "part"
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    return f"bp_{slug}_{digest}"


def compile_parts(
    name: str,
    params: Optional[Mapping[str, Any]],
    parts: Any,
    fs_version: str,
) -> Compiled:
    """Validate the tree and generate the FeatureScript source."""
    if not isinstance(name, str) or not name.strip():
        raise BuildError("name", "name must be a non-empty string")
    if params is not None and not isinstance(params, dict):
        raise BuildError("params", "params must be an object")
    if not isinstance(parts, dict) or not parts:
        raise BuildError("parts", "parts must be an object with at least one entry")
    env = evaluate_params(params or {})
    c = Ctx(env)
    results: List[Tuple[str, str]] = []
    part_paths: Dict[str, str] = {}
    names = set(parts)
    for key, tree in parts.items():
        if not isinstance(key, str) or not key.strip():
            raise BuildError("parts", "part names must be non-empty strings")
        if isinstance(tree, dict) and [k for k in tree if k != "id"] == ["enclosure"]:
            for pname, ppath, ptree in _expand_enclosure(c, key, tree):
                if pname in names:
                    raise BuildError(ppath, f"part name {pname!r} is already used by another parts entry")
                names.add(pname)
                res = c.compile(ptree, f"{ppath}/{pname.rsplit('_', 1)[1]}/", "3d")
                results.append((pname, res))  # type: ignore[arg-type]
                part_paths[pname] = ppath
            continue
        res = c.compile(tree, f"parts.{key}/", "3d")
        results.append((key, res))  # type: ignore[arg-type]

    root = Node("parts", None, "parts")
    for key, q in results:
        part_node = Node("part", None, part_paths.get(key, f"parts.{key}"))
        c.emit(
            part_node,
            [
                f"if (size(evaluateQuery(context, {q})) == 0)",
                f"    throw regenError({fs_string('part ' + key + ' ended up with no solid')});",
                f"setProperty(context, {{ \"entities\" : {q}, \"propertyType\" : PropertyType.NAME, "
                f"\"value\" : {fs_string(key)} }});",
            ],
        )
    del root

    ftype = feature_type_for(name)
    body = "\n".join("            " + ln for ln in c.out)
    source = (
        f"FeatureScript {fs_version};\n"
        f'import(path : "onshape/std/geometry.fs", version : "{fs_version}.0");\n'
        f"{_PRELUDE_HELPERS}\n"
        f'annotation {{ "Feature Type Name" : {fs_string(name)} }}\n'
        f"export const {ftype} = defineFeature(function(context is Context, id is Id, definition is map)\n"
        "    precondition\n"
        "    {\n"
        "    }\n"
        "    {\n"
        "        try\n"
        "        {\n"
        f"{body}\n"
        "        }\n"
        "        catch (bpErr)\n"
        "        {\n"
        "            bpReport(context, id, bpErr);\n"
        "        }\n"
        "    });\n"
    )
    eval_script = _eval_lambda(c.out)
    return Compiled(
        source,
        ftype,
        dict(c.op_paths),
        [k for k, _ in results],
        fs_version,
        list(c.diff_paths),
        eval_script,
    )


def _helpers_as_lambdas() -> str:
    """The prelude helpers rewritten as `const f = function(...) {...};`."""
    out = []
    for line in _PRELUDE_HELPERS.splitlines():
        m = re.match(r"function (\w+)\((.*)\)( returns \w+)?$", line)
        if m:
            out.append(f"const {m.group(1)} = function({m.group(2)})")
        elif line == "}":
            out.append("};")
        else:
            out.append(line)
    return "\n".join(out)


def _eval_lambda(body_lines: List[str]) -> str:
    """A lambda for the /featurescript endpoint: run the body, return the
    first error message (or an empty string if it ran clean)."""
    body = "\n".join("        " + ln for ln in body_lines)
    return (
        "function(context is Context, queries)\n"
        "{\n"
        f"{_helpers_as_lambdas()}\n"
        '    const id = newId() + "bpEval";\n'
        "    try\n"
        "    {\n"
        f"{body}\n"
        "    }\n"
        "    catch (outer)\n"
        "    {\n"
        "        return bpDescribe(outer);\n"
        "    }\n"
        '    return "";\n'
        "}\n"
    )


_ERR_RE = re.compile(r"bp@(.*?)@ (.*)", re.S)


def parse_node_error(message: str) -> Optional[Tuple[str, str]]:
    """Pull `(node_path, text)` out of an FS error message, if it has one."""
    m = _ERR_RE.search(message or "")
    return (m.group(1), m.group(2).strip()) if m else None
