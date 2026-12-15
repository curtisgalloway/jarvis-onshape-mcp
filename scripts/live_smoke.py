"""Live regression harness: drives the server's own tool handlers on a new doc.

Run from the repo root with credentials supplied by the environment:

    op-go run --env-file .env -- uv run python scripts/live_smoke.py 2>err.log

Every run creates a new Onshape document named "zz-mcp-probe ..." (the API key
cannot delete documents), so run it sparingly. Each check prints a `-- tool:`
line with the feature status, and a `CHECK` line with PASS or FAIL for the
geometry assertions. The exit code is 1 if any check failed.
"""

import asyncio
import json
import re
import struct
import sys

from onshape_mcp import server

FAILURES = []


async def t(_tool, **a):
    for attempt in range(6):
        out = await server.call_tool(_tool, a)
        txt = next((c.text for c in out if getattr(c, "type", "") == "text"), "")
        if "429" not in txt[:200]:
            break
        await asyncio.sleep(10 * (attempt + 1))
    try:
        d = json.loads(txt)
    except Exception:
        d = {"raw": txt}
    short = {k: d.get(k) for k in ("ok", "status", "feature_id", "error_message") if k in d}
    if "raw" in d:
        short = {"raw": d["raw"][:300]}
    print(f"-- {_tool} {a.get('name', '')}: {json.dumps(short)[:500]}")
    return d


def check(label, ok, detail=""):
    print(f"CHECK {'PASS' if ok else 'FAIL'}: {label} {detail}")
    if not ok:
        FAILURES.append(label)


def ents(d, kind):
    return [x for b in d.get("bodies", []) for x in b.get(kind, [])]


def stl_bounds(data):
    """Return (kind, min, max) of an STL's vertices, ASCII or binary."""
    if data[:5] == b"solid" and b"facet" in data[:400]:
        vs = [tuple(map(float, m)) for m in re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)]
        kind = "ascii"
    else:
        n = struct.unpack("<I", data[80:84])[0]
        vs = []
        for i in range(n):
            o = 84 + i * 50 + 12
            for k in range(3):
                vs.append(struct.unpack("<3f", data[o + 12 * k : o + 12 * k + 12]))
        kind = "binary"
    lo = [min(v[i] for v in vs) for i in range(3)]
    hi = [max(v[i] for v in vs) for i in range(3)]
    return kind, lo, hi


def exported_path(d):
    m = re.search(r"^Path: (.+)$", d.get("raw", ""), re.M)
    return m.group(1) if m else None


async def main():
    d = await t("create_document", name="zz-mcp-probe live smoke (delete me)")
    ids = dict(documentId=d["document_id"], workspaceId=d["workspace_id"], elementId=d["part_studio_id"])
    print("DOC", ids["documentId"])

    s = await t("create_sketch_rectangle", **ids, corner1=[0, 0], corner2=[40, 20], plane="Top", name="Base")
    await t("create_extrude", **ids, sketchFeatureId=s["feature_id"], depth=10, name="Box")
    top = {e["direction_axis"]: e for e in ents(await t("list_entities", **ids, kinds=["edges"], atZmm=10), "edges")}
    await t("create_fillet", **ids, radius=2, edgeIds=[top["-X"]["id"]], name="Fillet")
    await t("create_chamfer", **ids, distance=1, edgeIds=[top["+X"]["id"]], name="Chamfer")
    c = await t("create_sketch_circle", **ids, plane="Top", center=[8, 10], radius=2, name="HoleSk")
    h = await t("create_extrude", **ids, sketchFeatureId=c["feature_id"], depth=10, operationType="REMOVE", name="Hole")
    bot = [
        e
        for e in ents(await t("list_entities", **ids, kinds=["edges"], atZmm=0), "edges")
        if e["direction_axis"] in ("+X", "-X") and e["length"] > 0.03
    ]
    px = [e for e in bot if e["direction_axis"] == "+X"] or bot
    await t("create_linear_pattern", **ids, featureIds=[h["feature_id"]], distance=10, count=3, directionEdgeId=px[0]["id"], name="LinPat")

    cp = await t("create_circular_pattern", **ids, featureIds=[h["feature_id"]], count=2, angle=15, axis="Z", name="CircPat")
    check("circular pattern about world Z is OK", cp.get("status") == "OK", cp.get("error_message") or "")

    ps = await t("create_part_studio", documentId=ids["documentId"], workspaceId=ids["workspaceId"], name="Patterns")
    pid = dict(ids, elementId=ps.get("element_id") or ps.get("part_studio_id") or ps.get("id"))
    b2 = await t("create_sketch_rectangle", **pid, corner1=[0, 0], corner2=[40, 20], plane="Top", name="Base")
    await t("create_extrude", **pid, sketchFeatureId=b2["feature_id"], depth=10, name="Box")
    holes = []
    for name, center in (("HoleA", [30, 10]), ("HoleB", [10, 5]), ("HoleC", [30, 5])):
        sk = await t("create_sketch_circle", **pid, plane="Top", center=center, radius=1, name=name + "Sk")
        holes.append(await t("create_extrude", **pid, sketchFeatureId=sk["feature_id"], depth=10, operationType="REMOVE", name=name))
    cpa = await t("create_circular_pattern", **pid, featureIds=[holes[0]["feature_id"]], count=2, angle=15, axis="Z", name="PatA")
    check("pattern about world Z is OK (fresh studio)", cpa.get("status") == "OK", cpa.get("error_message") or "")
    cpb = await t("create_circular_pattern", **pid, featureIds=[holes[1]["feature_id"]], count=2, angle=15, axis="Z", name="PatB")
    check("second pattern about Z reuses the axis sketch", cpb.get("status") == "OK", cpb.get("error_message") or "")
    feats = json.dumps(await t("get_features", **pid))
    check("one Axis Z helper sketch only", feats.count("Axis Z (reference)") == 1, str(feats.count("Axis Z (reference)")))
    def at_corner(e):
        m = e["midpoint"]
        return (abs(m[0] - 0.04) < 1e-5 and abs(m[1] - 0.02) < 1e-5) or (
            abs(m[0] - 40) < 1e-3 and abs(m[1] - 20) < 1e-3
        )

    vert = [
        e
        for e in ents(await t("list_entities", **pid, kinds=["edges"], atZmm=5), "edges")
        if e["direction_axis"] in ("+Z", "-Z") and at_corner(e)
    ]
    if vert:
        cpe = await t("create_circular_pattern", **pid, featureIds=[holes[2]["feature_id"]], count=2, angle=15, axisEdgeId=vert[0]["id"], name="PatC edge")
        check("circular pattern about axisEdgeId is OK", cpe.get("status") == "OK", cpe.get("error_message") or "")
    else:
        check("found a vertical body edge for axisEdgeId", False)
    rs = await t("create_sketch_rectangle", **pid, plane="Front", corner1=[50, 0], corner2=[55, 10], name="RevEdgeSk")
    if vert:
        rve = await t("create_revolve", **pid, sketchFeatureId=rs["feature_id"], axisEdgeId=vert[0]["id"], angle=90, name="RevEdge")
        check("revolve about axisEdgeId is OK", rve.get("status") == "OK", rve.get("error_message") or "")

    cy = await t("create_sketch_circle", **ids, plane="Top", center=[40, 10], radius=5, name="CylSk")
    await t("create_extrude", **ids, sketchFeatureId=cy["feature_id"], depth=10, name="Cyl")
    bd = (await t("get_body_details", **ids))["raw"]
    blocks = re.split(r"\*\*Body: ", bd)[1:]
    bodies = {b.split("*")[0]: ("radius=0.005000" in b) for b in blocks}
    cyl_b = [k for k, v in bodies.items() if v]
    box_b = [k for k, v in bodies.items() if not v]
    await t("create_boolean", **ids, booleanType="SUBTRACT", toolBodyIds=cyl_b, targetBodyIds=box_b, name="Sub")

    for axis, plane, rect in (("Z", "Front", ([60, 0], [65, 10])), ("X", "Top", ([-30, 70], [-20, 80])), ("Y", "Right", ([20, 60], [30, 65]))):
        r = await t("create_sketch_rectangle", **ids, plane=plane, corner1=rect[0], corner2=rect[1], name=f"RevSk{axis}")
        rv = await t("create_revolve", **ids, sketchFeatureId=r["feature_id"], axis=axis, angle=360, name=f"Rev{axis}")
        check(f"revolve about world {axis} is OK", rv.get("status") == "OK", rv.get("error_message") or "")

    bb = await t("get_bounding_box", **ids)
    print("BBOX", json.dumps(bb))
    check("bounding box is compact mm", set(bb) == {"min_mm", "max_mm", "size_mm"})
    check("revolve about Z reaches radius 65 mm", bb.get("min_mm", [0])[0] <= -64.9 and bb.get("max_mm", [0])[0] >= 64.9)

    bf = ents(await t("list_entities", **ids, kinds=["faces"], outwardAxis="-Z"), "faces")
    if bf:
        await t("create_shell", **ids, thickness=1, faceIds=[bf[0]["id"]], name="Shell")

    ex = await t("export_part_studio", **ids, format="STL")
    path = exported_path(ex)
    print("EXPORT STL", path)
    check("STL file has .stl extension", bool(path) and path.endswith(".stl"))
    if path:
        kind, lo, hi = stl_bounds(open(path, "rb").read())
        bb2 = await t("get_bounding_box", **ids)
        close = all(abs(a - b) < 0.05 for a, b in zip(lo + hi, bb2["min_mm"] + bb2["max_mm"]))
        print("STL", kind, [round(x, 3) for x in lo], [round(x, 3) for x in hi])
        check("STL is binary", kind == "binary")
        check("STL vertex bounds match bounding box in mm", close)
    for fmt, ext in (("STEP", ".step"), ("PARASOLID", ".x_t")):
        e2 = await t("export_part_studio", **ids, format=fmt)
        p2 = exported_path(e2)
        check(f"{fmt} file has {ext} extension", bool(p2) and p2.endswith(ext), p2 or "")

    asm = await t("create_assembly", documentId=ids["documentId"], workspaceId=ids["workspaceId"], name="Asm")
    ai = await t("add_assembly_instance", documentId=ids["documentId"], workspaceId=ids["workspaceId"], elementId=asm["element_id"], partStudioElementId=ids["elementId"])
    ea = await t("export_assembly", documentId=ids["documentId"], workspaceId=ids["workspaceId"], elementId=asm["element_id"], format="STL")
    pa = exported_path(ea)
    print("EXPORT ASM STL", pa)
    check("assembly STL has .stl extension", bool(pa) and pa.endswith(".stl"))
    if pa:
        kind, lo, hi = stl_bounds(open(pa, "rb").read())
        print("ASM STL", kind, [round(x, 3) for x in lo], [round(x, 3) for x in hi])
        check("assembly STL is binary", kind == "binary")
        check("assembly STL is in mm", max(hi) > 10)

    print("FAILED CHECKS:", FAILURES or "none")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
