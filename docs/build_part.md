# `build_part`: OpenSCAD-style parts in one call

**Terms**
- **CSG tree**: a nested description of a solid built from primitives
  (box, cylinder) combined by boolean operations (union, difference,
  intersection), as in OpenSCAD.
- **FeatureScript (FS)**: Onshape's language for defining features. A
  *custom feature* is FS source stored in a *Feature Studio* element and
  instantiated in a *Part Studio* (the element that holds parts).
- **Node path**: the JSON-pointer-like location of a node in the tree,
  e.g. `parts.base/difference[1]/translate`.

## Goal

Make a simple part (an enclosure, a bracket, a spacer) as cheap to build
in Onshape as it is in OpenSCAD: one tool call describes the whole part,
one call rebuilds it after a change, and the reply says whether it came out
the size you meant. The existing tools (sketch, extrude, fillet with edge
IDs) stay for editing native features; `build_part` is the fast path.

## Decisions (made 2026-12-15)

- Input is a **JSON CSG tree** with OpenSCAD names, validated before
  anything is sent. Repetition uses pattern nodes, not loops.
- Output is **one FeatureScript custom feature** per `build_part` name. It
  regenerates as a unit: it succeeds or fails as a whole.
- v1 includes **enclosure helpers** (rounded box, shell with lid and lip,
  standoffs, port cutouts).
- v1 **bakes parameter values into the FS source** (see Parameters).
  Binding them to Variable Studio variables is a later step.

## Tool surface

```
build_part(
  documentId, workspaceId, elementId,   # target Part Studio
  name: str,                            # feature name; same name = rebuild in place
  params: {str: number|str} = {},       # named values, usable in expressions
  parts: {str: Node},                   # one entry per output part (part name -> tree)
  render: bool = true,                  # include iso + top renders in the reply
  dry_run: bool = false,                # return the generated FS, change nothing
  keep_failed: bool = false,            # keep an ERROR feature for debugging
)
```

### Rebuild in place

`name` identifies the build. The first call creates a Feature Studio
element named `build_part: <name>` and a Part Studio feature named
`<name>`. A later call with the same `name` uploads the new source to the
same Feature Studio and updates the existing feature to the new
microversion, so the feature tree does not grow on each iteration. This
is the OpenSCAD "edit, F5" loop.

### Reply

```
{ ok, status, feature_id, name,
  parts: [{name, volume_mm3, bbox_mm: {min:[x,y,z], max:[x,y,z], size:[x,y,z]}}],
  warnings: [...],
  error: {node_path, message} | null,
  images: [...]            # when render=true
}
```

On a FeatureScript error, map the failing operation back to its node path
(every generated operation id embeds the node's index, see Code
generation) and report Onshape's message. On ERROR the feature is rolled
back (deleted, or on a rebuild restored to the previous source) unless
`keep_failed` is set; the reply says which happened.

## Units and frame

Millimeters and degrees, Z up, world origin. Like OpenSCAD, primitives
start at the origin corner unless `center: true`. Numbers are plain
numbers; any numeric field may instead be an expression string.

## Parameters

`params` maps names to numbers or expression strings. Expressions may use
params defined earlier in the dict, `+ - * / **`, parentheses, and
`min max abs sqrt sin cos tan` (degrees), `pi`. Evaluate them in Python
with a whitelist AST evaluator (never `eval`); an unknown name is an error
naming the node path. The FS source receives literal numbers.

## Nodes

Every node is an object with exactly one key naming its type, plus
optional `"id": "<label>"` that is used in error paths and as the body's
name if it ends up a top-level part. Children are a node or a list.

### 3D primitives

| Node | Fields |
|---|---|
| `box` | `size: [x,y,z]`, `center: false` |
| `rounded_box` | `size`, `r` (corner radius), `edges: "vertical"` (or `"all"`), `center: false` |
| `cylinder` | `h`, `r` or `d`, optional `r2`/`d2` for a cone, `center: false` (centered in Z only, axis is Z) |
| `sphere` | `r` or `d` |

### 2D shapes and extrusion

2D shapes live in the XY plane and are only valid inside `extrude`.

| Node | Fields |
|---|---|
| `rect` | `size: [x,y]`, `center: false`, `at: [x,y]` (offset, default origin) |
| `rounded_rect` | `size`, `r`, `center: false`, `at` |
| `circle` | `r` or `d`, `at` |
| `polygon` | `points: [[x,y], ...]` |
| `extrude` | `h`, `child: <2D node or list>`, `center: false` |

### Transforms

| Node | Fields |
|---|---|
| `translate` | `v: [x,y,z]`, `child` |
| `rotate` | `a: [x,y,z]` degrees, applied X then Y then Z (OpenSCAD order), `child` |
| `mirror` | `normal: [x,y,z]`, `child`, `keep: false` (true keeps the original too) |

### Booleans

`union: [...]`, `difference: [first, ...subtract]`,
`intersection: [...]`. A `difference` whose subtracted parts miss the
first solid is a warning (Onshape reports a no-op), not an error.

### Edge finishing

| Node | Fields |
|---|---|
| `fillet` | `r`, `edges: selector`, `child` |
| `chamfer` | `d`, `edges: selector`, `child` |

Selectors, applied to the child's result: `"all"`, `"vertical"`
(parallel to Z), `"top"` (edges of the face with the highest Z),
`"bottom"`, `"top_outer"`/`"bottom_outer"` (outer loop only). No edge IDs:
the point of this tool is that you never look them up.

### Patterns

| Node | Fields |
|---|---|
| `grid` | `count: [nx,ny,nz]` (missing = 1), `step: [dx,dy,dz]`, `child` |
| `circular` | `count`, `angle: 360` (total sweep), `child` (around the Z axis through the origin) |

### Holes

`hole`: `d`, `depth` (default: through, i.e. a long tool), optional
`cbore_d` + `cbore_depth` or `csink_d` (90°). It is a tool solid pointing
down -Z from its origin, meant for `difference`. Place it with
`translate`.

### Enclosure helpers

`enclosure` builds one or two parts and is only valid at the top level of
`parts` (it supplies its own part names, `<key>_base` and `<key>_lid`).

```
{"enclosure": {
  "inner": [x, y, z],          # cavity size (or "outer": [...])
  "wall": 2, "floor": 2,       # thickness; "lid" thickness defaults to "floor"
  "r": 3,                      # outer vertical corner radius
  "split": {"lid_h": 8,        # lid height (outer), measured from the top
            "lip_h": 2, "clearance": 0.2},   # optional lip on the base
  "layout": "print",           # "print": lid beside base, upside down; "assembled": stacked
  "standoffs": [{"at": [x,y], "h": 5, "od": 6, "hole_d": 2.5}],   # on the inner floor
  "cutouts": [{"face": "+X", "shape": "rect", "size": [9,3.5],
               "pos": 0, "z": 6, "r": 1}],
  "extra": {"base": [<node>...], "lid": [<node>...]}   # unioned (or "subtract": [...])
}}
```

- The inner cavity is centered on X and Y; the base sits on Z=0.
- Standoff and cutout positions are in the enclosure frame: `at` is X,Y
  from the cavity center; a side cutout's `pos` is the horizontal offset
  along the face from its center (positive to the right seen from
  outside) and `z` is its center height above Z=0 of the assembled
  enclosure. `face` is `+X -X +Y -Y` (side walls) or `top`/`bottom`.
- `shape` is `rect`, `rounded_rect` (with `r`) or `circle` (with `d`).

## Code generation

Compile the tree to one `defineFeature` whose body is straight-line FS:
each node becomes one or more operations with ids
`id + ("n" ~ <index>)` and `<index>` recorded against the node path, so
a failing operation's id maps back to its node. Each subtree returns the
query of its result bodies; booleans use `opBoolean`, transforms
`opTransform`, primitives `fCuboid`/`fCylinder`/`fSphere` or a sketch plus
`opExtrude`, fillets `opFillet` with a query built from the selector.
Tool bodies consumed by a boolean are deleted. Each top-level part ends
with exactly one solid body named by its key (`setProperty` NAME).

Keep the generator pure (tree in, FS source and index map out) in
`onshape_mcp/csg/`, so it is unit-testable without Onshape.

## Implementation notes (2026-12-15, from live testing)

- **Rebuild lookup.** The feature id is recorded in a trailing comment of the
  uploaded source (`// build_part feature id: <id>`), so a rebuild reads the
  Feature Studio `build_part: <name>` and updates the feature by id. It never
  lists the Part Studio's features: that endpoint, and the featurescript
  evaluate endpoint, are heavily rate limited on shared API keys. Onshape
  ignores a client-chosen feature id on create, so the first build uploads
  twice (the second upload writes the id).
- **Error text.** Onshape exposes no error message for a failed custom
  feature, and discards the bodies of a feature that ends in ERROR. The
  generated source wraps each node in try/catch, and on a failure leaves a
  small marker body named `bp-error bp@<node path>@ <message>` and reports a
  WARNING (bodies survive a warning). The tool reads the marker from the part
  list, then rolls back (deletes the feature, or restores the previous source
  on a rebuild), so the marker never outlives the call. The reply reports
  status ERROR.
- **Parts and bbox** come from `/parts`, per-part `massproperties` and
  `boundingboxes?tight=true`.
- `difference` that removes nothing leaves the feature at INFO; the reply
  warns and lists the difference nodes.

- **Enclosure (2026-12-15).** An `enclosure` is expanded in Python into two
  plain CSG trees (`<key>_base`, `<key>_lid`) built by the ordinary nodes, so
  each operation keeps its try/catch. Generated nodes carry a `_path`
  override, so errors read `parts.case/enclosure/cutouts[0]`,
  `.../standoffs[1]/hole`, `.../layout`, `.../extra.base[0]/...`. It is
  rejected anywhere but the top level of `parts`. Choices the design left open:
  - **Lip geometry (differs from the line "lip outer = cavity - 2x clearance").**
    The lip is a ring on top of the base wall, flush with the cavity on its
    inside, `(wall - clearance) / 2` thick. The lid has a rebate over its
    bottom `lip_h` that leaves a gap of `clearance` all round and a rim of
    `(wall - clearance) / 2`. This is why `clearance >= wall` is rejected.
    `lip_h` must be less than the lid wall height (`lid_h - lid`).
  - Height is `floor + inner z + lid`; the split plane is at `height - lid_h`.
    `lid_h` must be less than the height and greater than the lid thickness.
    Without `split` the result is one open base (`<key>_base`) and `lid`,
    `layout` and `top` cutouts have no meaning (`top` is an error).
  - `print` layout flips the lid about X and sets it 5 mm to the +X side of the
    base on Z=0. `assembled` leaves both in place (the lip overlaps the lid's
    rebate in Z, so the base bbox reaches `split + lip_h`).
  - Cutouts are applied to each part they touch (side cutouts by Z range;
    `top` to the lid, `bottom` to the base). The tool starts 0.5 mm inside
    the cavity and runs 1 mm past the outside. A cutout whose edge is exactly
    tangent to a step in the lid (the rebate top, the cavity roof) makes
    Onshape report `BOOLEAN_NON_MANIFOLD_RESULT`; nudge it by a fraction of
    a millimeter. For `top` and `bottom`, `pos` is `[x, y]` and `z` is not
    allowed. Side cutouts must lie within `0..height` and the cavity span.
  - `extra` keys are `base`, `lid` (unioned) and `base_subtract`,
    `lid_subtract` (subtracted), all in the assembled frame, before `layout`.
  - Standoffs run from 1 mm inside the floor to `floor + h`; the hole is
    `h` deep. A standoff must fit the cavity rectangle and be at most the
    cavity height. Part names that collide with another `parts` key are
    rejected.
  - Live (acceptance 4): the measured volumes and bboxes match hand
    computation within 0.01 %; the +X cutout volume drop equals
    `rounded-rect area x wall`; each face (-X, +Y, -Y, top, bottom) removes
    the volume of its hole from the expected part only. Not verified live: the
    sign of `pos` on a face (only volumes were checked, and the harness
    cutouts at `pos` != 0 would give the same volume mirrored).

## Out of scope for v1

Hull and Minkowski, text, imported meshes, loops and modules, Variable
Studio binding, assemblies.

## Acceptance

Live, on fresh documents, each with volume and bbox checked against
hand-computed values:

1. A 20 mm cube minus a centered 10 mm through-hole: volume within 0.1 %.
2. `rounded_box` 60×40×20, r 4, then a top-edge fillet 1: builds, bbox exact.
3. A `grid` of 4×3 holes in a plate and a `circular` pattern of 6 holes.
4. An enclosure (inner 50×30×20, wall 2, floor 2, r 3, lid 8 with lip,
   two standoffs, a USB-C cutout on +X, layout `print`): two parts named
   `case_base` and `case_lid`, both single solids, the lid fits the lip
   (lip outer = cavity − 2×clearance).
5. Rebuild with the same name and a changed param: the feature count in
   the Part Studio does not grow, the geometry changes.
6. A deliberately bad tree (a cutout on a face that doesn't exist; an
   unknown param) fails before any API call with a node path; a tree
   that fails in FS reports the node path and leaves no feature behind.
