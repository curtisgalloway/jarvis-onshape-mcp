"""Live regression harness for the build_part tool (docs/build_part.md,
acceptance items 1 to 7, item 4 being the enclosure).

Creates a few scratch documents named "zz-mcp-probe build_part ..." (the API
key cannot delete documents, so the count is kept small) and checks measured
volume and bounding box against hand-computed values.

Usage:
    op-go run --env-file .env -- uv run python scripts/live_build_part.py
    op-go run --env-file .env -- uv run python scripts/live_build_part.py enclosure
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from onshape_mcp import server  # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}".rstrip())
    if not ok:
        FAILURES.append(label)


async def call(name: str, args: dict) -> dict:
    out = await server.call_tool(name, args)
    return json.loads(out[0].text)


async def new_doc(label: str, prefix: str = "zz-mcp-probe build_part") -> dict:
    doc = await call("create_document", {"name": f"{prefix} {label}"})
    return {
        "documentId": doc["document_id"],
        "workspaceId": doc["workspace_id"],
        "elementId": doc["part_studio_id"],
    }


async def build(ps: dict, name: str, parts: dict, params: dict | None = None, **kw) -> dict:
    args = {**ps, "name": name, "parts": parts, "render": kw.pop("render", False), **kw}
    if params is not None:
        args["params"] = params
    return await call("build_part", args)


def part(reply: dict, name: str) -> dict:
    return next(p for p in reply["parts"] if p["name"] == name)


def close(actual: float, expected: float, rel: float) -> bool:
    return abs(actual - expected) <= rel * abs(expected)


def bbox_is(p: dict, size: list[float], tol: float = 0.01) -> bool:
    return all(abs(a - b) <= tol for a, b in zip(p["bbox_mm"]["size"], size))


async def item1(ps: dict) -> None:
    r = await build(
        ps,
        "cube_hole",
        {
            "cube": {
                "difference": [
                    {"box": {"size": [20, 20, 20]}},
                    {"translate": {"v": [10, 10, 20], "child": {"hole": {"d": 10}}}},
                ]
            }
        },
    )
    check("1 builds", r.get("ok") is True, str(r.get("error")))
    p = part(r, "cube")
    expected = 8000 - math.pi * 25 * 20
    check("1 volume", close(p["volume_mm3"], expected, 0.001), f"{p['volume_mm3']} vs {expected:.2f}")
    check("1 bbox 20x20x20", bbox_is(p, [20, 20, 20]), str(p["bbox_mm"]["size"]))


async def item2(ps: dict) -> None:
    r = await build(
        ps,
        "rbox",
        {
            "rbox": {
                "fillet": {
                    "r": 1,
                    "edges": "top_outer",
                    "child": {"rounded_box": {"size": [60, 40, 20], "r": 4}},
                }
            }
        },
    )
    check("2 builds", r.get("ok") is True, str(r.get("error")))
    p = part(r, "rbox")
    corners = 4 * 16 * (1 - math.pi / 4) * 20
    plain = 60 * 40 * 20 - corners
    # The top fillet removes about (1 - pi/4) r^2 per unit of rim length.
    rim = 2 * (52 + 32) + 2 * math.pi * 4
    expected = plain - (1 - math.pi / 4) * rim
    check("2 volume", close(p["volume_mm3"], expected, 0.003), f"{p['volume_mm3']} vs ~{expected:.1f}")
    check("2 bbox 60x40x20", bbox_is(p, [60, 40, 20]), str(p["bbox_mm"]["size"]))


async def item3(ps: dict) -> None:
    r = await build(
        ps,
        "patterns",
        {
            "plate": {
                "difference": [
                    {"box": {"size": [100, 80, 5]}},
                    {
                        "translate": {
                            "v": [10, 10, 5],
                            "child": {
                                "grid": {
                                    "count": [4, 3],
                                    "step": [20, 20],
                                    "child": {"hole": {"d": 6}},
                                }
                            },
                        }
                    },
                ]
            },
        },
    )
    check("3 builds", r.get("ok") is True, str(r.get("error")))
    plate = part(r, "plate")
    exp_plate = 100 * 80 * 5 - 12 * math.pi * 9 * 5
    check("3 grid volume", close(plate["volume_mm3"], exp_plate, 0.001), f"{plate['volume_mm3']} vs {exp_plate:.2f}")
    check("3 plate bbox", bbox_is(plate, [100, 80, 5]), str(plate["bbox_mm"]["size"]))
    r2 = await build(
        ps,
        "circ",
        {
            "ring": {
                "difference": [
                    {"cylinder": {"h": 5, "r": 30}},
                    {
                        "translate": {
                            "v": [0, 0, 5],
                            "child": {
                                "circular": {
                                    "count": 6,
                                    "child": {"translate": {"v": [20, 0, 0], "child": {"hole": {"d": 4}}}},
                                }
                            },
                        }
                    },
                ]
            }
        },
    )
    check("3 circular builds", r2.get("ok") is True, str(r2.get("error")))
    ring = part(r2, "ring")
    exp_ring = math.pi * 900 * 5 - 6 * math.pi * 4 * 5
    check("3 circular volume", close(ring["volume_mm3"], exp_ring, 0.001), f"{ring['volume_mm3']} vs {exp_ring:.2f}")


def rrect(a: float, b: float, r: float) -> float:
    """Area of an a x b rectangle with corner radius r."""
    return a * b - (4 - math.pi) * r * r


def enclosure_tree(cutout: bool, layout: str) -> dict:
    enc = {
        "inner": [50, 30, 20],
        "wall": 2,
        "floor": 2,
        "r": 3,
        "split": {"lid_h": 8, "lip_h": 2, "clearance": 0.2},
        "layout": layout,
        "standoffs": [
            {"at": [-15, 0], "h": 5, "od": 6, "hole_d": 2.5},
            {"at": [15, 0], "h": 5, "od": 6, "hole_d": 2.5},
        ],
    }
    if cutout:
        enc["cutouts"] = [
            {"face": "+X", "shape": "rounded_rect", "size": [9, 3.5], "r": 1.2, "pos": 0, "z": 6}
        ]
    return {"case": {"enclosure": enc}}


async def item4(ps: dict) -> None:
    # Hand computation (mm; rrect(a, b, r) = a*b - (4 - pi) r^2):
    #   outer 54 x 34 (inner 50 x 30 + 2 x wall 2), r 3; cavity r = 3 - 2 = 1.
    #   height H = floor 2 + inner 20 + lid 2 (lid thickness = floor) = 24.
    #   lid_h 8 => split plane z_s = 24 - 8 = 16; lip_h 2 => lip z 16..18.
    #   lip thickness t = (wall - clearance)/2 = 0.9, so the lip ring is
    #   rrect(51.8, 31.8, 1.9) - rrect(50, 30, 1) (outer radius 1 + 0.9).
    #   Lid rebate (over the lip, 2 mm deep) is offset t + clearance = 1.1:
    #   rrect(52.2, 32.2, 2.1).
    #   Standoff: ring od 6, hole 2.5, 5 tall from the floor top; two of them.
    #   base = rrect(54,34,3)*16 - rrect(50,30,1)*14 + lip ring*2 + 2 standoffs
    #   lid  = rrect(54,34,3)*8 - rrect(52.2,32.2,2.1)*2 (z 16..18)
    #          - rrect(50,30,1)*4 (cavity above the rebate, z 18..22)
    #   cutout drop = rrect(9, 3.5, 1.2) * wall 2 (the USB-C slot on +X, z 6).
    #   bboxes: base 54 x 34 x 18 (lip tops out at 18), lid 54 x 34 x 8.
    #   print layout puts the lid 5 mm to the right of the base, upside down on
    #   z 0..8: x from 59 - 27 = 32 to 86. Assembled: lid z 16..24.
    outer = rrect(54, 34, 3)
    cavity = rrect(50, 30, 1)
    lip_ring = rrect(51.8, 31.8, 1.9) - cavity
    standoff = math.pi * (3**2 - 1.25**2) * 5
    base_v = outer * 16 - cavity * 14 + lip_ring * 2 + 2 * standoff
    lid_v = outer * 8 - rrect(52.2, 32.2, 2.1) * 2 - cavity * 4
    drop = rrect(9, 3.5, 1.2) * 2

    plain = await build(ps, "case", enclosure_tree(False, "print"))
    check("4 builds without cutout", plain.get("ok") is True, str(plain.get("error")))
    names = sorted(p["name"] for p in plain["parts"])
    check("4 two parts named case_base, case_lid", names == ["case_base", "case_lid"], str(names))
    base0 = part(plain, "case_base")["volume_mm3"]
    check("4 base volume (no cutout)", close(base0, base_v, 0.005), f"{base0} vs {base_v:.1f}")
    check("4 lid volume", close(part(plain, "case_lid")["volume_mm3"], lid_v, 0.005), f"{part(plain, 'case_lid')['volume_mm3']} vs {lid_v:.1f}")

    r = await build(ps, "case", enclosure_tree(True, "print"))
    check("4 rebuilds with cutout", r.get("ok") is True, str(r.get("error")))
    check("4 same feature id on rebuild", r.get("feature_id") == plain.get("feature_id"))
    base, lid = part(r, "case_base"), part(r, "case_lid")
    check("4 base volume", close(base["volume_mm3"], base_v - drop, 0.005), f"{base['volume_mm3']} vs {base_v - drop:.1f}")
    check("4 lid volume (cutout leaves the lid alone)", close(lid["volume_mm3"], lid_v, 0.005), f"{lid['volume_mm3']} vs {lid_v:.1f}")
    got_drop = base0 - base["volume_mm3"]
    check("4 cutout goes through the wall", close(got_drop, drop, 0.03), f"volume drop {got_drop:.2f} vs {drop:.2f}")
    check("4 base bbox 54x34x18", bbox_is(base, [54, 34, 18]), str(base["bbox_mm"]["size"]))
    check("4 lid bbox 54x34x8", bbox_is(lid, [54, 34, 8]), str(lid["bbox_mm"]["size"]))
    lmin, lmax = lid["bbox_mm"]["min"], lid["bbox_mm"]["max"]
    check("4 print lid beside the base on z 0..8", abs(lmin[2]) < 0.01 and abs(lmin[0] - 32) < 0.01 and abs(lmax[0] - 86) < 0.01, f"{lmin} {lmax}")
    studio = [p["name"] for p in await parts_in_studio(ps)]
    check("4 exactly two solids in the studio", sorted(studio) == ["case_base", "case_lid"], str(studio))

    a = await build(ps, "case", enclosure_tree(True, "assembled"))
    check("4 assembled builds", a.get("ok") is True, str(a.get("error")))
    ab, al = part(a, "case_base"), part(a, "case_lid")
    check("4 assembled base z 0..18", abs(ab["bbox_mm"]["min"][2]) < 0.01 and abs(ab["bbox_mm"]["max"][2] - 18) < 0.01, str(ab["bbox_mm"]))
    check("4 assembled lid z 16..24", abs(al["bbox_mm"]["min"][2] - 16) < 0.01 and abs(al["bbox_mm"]["max"][2] - 24) < 0.01, str(al["bbox_mm"]))
    check("4 assembled lid x/y match the base", all(abs(x - y) < 0.01 for x, y in zip(al["bbox_mm"]["min"][:2] + al["bbox_mm"]["max"][:2], ab["bbox_mm"]["min"][:2] + ab["bbox_mm"]["max"][:2])))
    check("4 assembled volumes unchanged", close(ab["volume_mm3"], base_v - drop, 0.005) and close(al["volume_mm3"], lid_v, 0.005))

    # Every face: a 3 mm round hole through a 2 mm wall (or the 2 mm lid
    # top / floor) removes pi * 1.5^2 * 2 from the part it lands in. Side
    # cutouts at z 20 land in the lid, at z 6 in the base.
    hole = math.pi * 2.25 * 2
    faces = [
        ("-X", {"z": 6, "pos": 5}, "case_base"),
        ("+Y", {"z": 6, "pos": -5}, "case_base"),
        ("-Y", {"z": 20, "pos": 5}, "case_lid"),
        ("+Y", {"z": 20, "pos": 5}, "case_lid"),
        ("top", {"pos": [5, 3]}, "case_lid"),
        ("bottom", {"pos": [5, 3]}, "case_base"),
    ]
    for face, extra_fields, owner in faces:
        t = enclosure_tree(False, "assembled")
        t["case"]["enclosure"]["cutouts"] = [{"face": face, "shape": "circle", "d": 3, **extra_fields}]
        rr = await build(ps, "case", t)
        if rr.get("ok") is not True:
            check(f"4 {face} cutout builds", False, str(rr.get("error")))
            continue
        want = {"case_base": base0, "case_lid": lid_v}
        other = "case_lid" if owner == "case_base" else "case_base"
        d_owner = want[owner] - part(rr, owner)["volume_mm3"]
        d_other = want[other] - part(rr, other)["volume_mm3"]
        check(
            f"4 {face} z={extra_fields.get('z')} cutout cuts {owner} only",
            close(d_owner, hole, 0.03) and abs(d_other) < 1,
            f"drop {d_owner:.2f} vs {hole:.2f}; other {d_other:.2f}",
        )

    bad = enclosure_tree(True, "print")
    bad["case"]["enclosure"]["cutouts"][0]["face"] = "left"
    rej = await build(ps, "case", bad)
    check(
        "4 bad face rejected before the API with a node path",
        rej.get("status") == "INVALID" and rej["error"]["node_path"] == "parts.case/enclosure/cutouts[0]",
        str(rej.get("error")),
    )


async def count_features(ps: dict) -> int | None:
    """Feature count, or None when the (heavily rate-limited) listing is refused."""
    try:
        feats = await server.client.get(
            f"/api/v9/partstudios/d/{ps['documentId']}/w/{ps['workspaceId']}"
            f"/e/{ps['elementId']}/features"
        )
        return len(feats.get("features", []))
    except Exception as e:  # noqa: BLE001
        print(f"  (feature listing unavailable: {str(e)[:60]})")
        return None


async def parts_in_studio(ps: dict) -> list[dict]:
    return await server.client.get(
        f"/api/v9/parts/d/{ps['documentId']}/w/{ps['workspaceId']}/e/{ps['elementId']}"
    )


async def item5(ps: dict) -> None:
    tree = {"block": {"box": {"size": ["w", 10, 10]}}}
    a = await build(ps, "resize", tree, params={"w": 20})
    n1 = await count_features(ps)
    b = await build(ps, "resize", tree, params={"w": 30})
    n2 = await count_features(ps)
    check("5 first build", a.get("ok") is True, str(a.get("error")))
    check("5 rebuild", b.get("ok") is True, str(b.get("error")))
    check("5 same feature id", a.get("feature_id") == b.get("feature_id"), f"{a.get('feature_id')} {b.get('feature_id')}")
    check("5 rebuilt flag", b.get("rebuilt") is True)
    check("5 geometry changed", close(part(b, "block")["volume_mm3"], 3000, 0.001), str(part(b, "block")["volume_mm3"]))
    if n1 is not None and n2 is not None:
        check("5 feature count did not grow", n1 == n2, f"{n1} -> {n2}")
    names = [p["name"] for p in await parts_in_studio(ps)]
    check("5 still exactly one part", names == ["block"], str(names))
    # A failing rebuild restores the previous source: same part, same size.
    bad = await build(
        ps,
        "resize",
        {"block": {"fillet": {"r": 30, "edges": "all", "child": {"box": {"size": [10, 10, 10]}}}}},
    )
    check("5 failing rebuild reported", bad.get("ok") is False and bad.get("rolled_back") is True, str(bad.get("error")))
    again = await build(ps, "resize", tree, params={"w": 30})
    check(
        "5 rebuild after a rolled-back failure",
        again.get("ok") is True and close(part(again, "block")["volume_mm3"], 3000, 0.001),
        str(again.get("error") or part(again, "block")),
    )
    names = [p["name"] for p in await parts_in_studio(ps)]
    check("5 still exactly one part after rollback", names == ["block"], str(names))


async def item6(ps: dict) -> None:
    bad_param = await build(ps, "bad", {"x": {"box": {"size": ["nope", 5, 5]}}})
    check(
        "6 unknown param fails before the API",
        bad_param.get("status") == "INVALID" and bad_param["error"]["node_path"] == "parts.x/box",
        str(bad_param.get("error")),
    )
    bad_node = await build(ps, "bad", {"x": {"enclosure": {}}})
    check("6 unknown node fails before the API", bad_node.get("status") == "INVALID", str(bad_node.get("error")))
    r = await build(
        ps,
        "toobig",
        {"x": {"difference": [{"fillet": {"r": 30, "edges": "top_outer", "child": {"box": {"size": [10, 10, 10]}}}}, {"box": {"size": [1, 1, 1]}}]}},
    )
    check("6 regen failure reported", r.get("ok") is False and r.get("status") == "ERROR", str(r.get("error")))
    check(
        "6 failure names the fillet node",
        (r.get("error") or {}).get("node_path") == "parts.x/difference[0]/fillet",
        str(r.get("error")),
    )
    check("6 rolled back", r.get("rolled_back") is True)
    leftovers = await parts_in_studio(ps)
    check("6 no part left behind", leftovers == [], str(leftovers))


async def item7(ps: dict) -> None:
    """The remaining node types, each against a hand-computed volume."""
    pi = math.pi
    cases = {
        "rrect": (
            {"extrude": {"h": 5, "child": {"rounded_rect": {"size": [30, 20], "r": 4}}}},
            5 * (600 - (4 - pi) * 16),
            [30, 20, 5],
        ),
        "tri": (
            {"extrude": {"h": 2, "child": {"polygon": {"points": [[0, 0], [10, 0], [0, 10]]}}}},
            100,
            [10, 10, 2],
        ),
        "ball": ({"sphere": {"r": 5}}, 4 / 3 * pi * 125, [10, 10, 10]),
        "cone": ({"cylinder": {"h": 10, "r": 5, "r2": 2}}, pi / 3 * 10 * (25 + 10 + 4), [10, 10, 10]),
        "cbore": (
            {
                "difference": [
                    {"box": {"size": [20, 20, 10]}},
                    {"translate": {"v": [10, 10, 10], "child": {"hole": {"d": 4, "cbore_d": 8, "cbore_depth": 3}}}},
                ]
            },
            4000 - (pi * 16 * 3 + pi * 4 * 7),
            [20, 20, 10],
        ),
        "csink": (
            {
                "difference": [
                    {"box": {"size": [20, 20, 10]}},
                    {"translate": {"v": [10, 10, 10], "child": {"hole": {"d": 4, "csink_d": 8}}}},
                ]
            },
            4000 - (pi / 3 * 2 * (16 + 8 + 4) + pi * 4 * 8),
            [20, 20, 10],
        ),
        "mirror": (
            {"union": [{"mirror": {"normal": [1, 0, 0], "keep": True, "child": {"box": {"size": [10, 10, 10]}}}}]},
            2000,
            [20, 10, 10],
        ),
        "rot": ({"rotate": {"a": [0, 0, 90], "child": {"box": {"size": [10, 2, 2]}}}}, 40, [2, 10, 2]),
        "cham": ({"chamfer": {"d": 1, "edges": "bottom", "child": {"box": {"size": [10, 10, 10]}}}}, 980.7, [10, 10, 10]),
        "octant": (
            {"intersection": [{"box": {"size": [10, 10, 10]}}, {"sphere": {"r": 6}}]},
            4 / 3 * pi * 216 / 8,
            [6, 6, 6],
        ),
    }
    r = await build(ps, "shapes", {k: tree for k, (tree, _, _) in cases.items()})
    check("7 builds", r.get("ok") is True, str(r.get("error")))
    for k, (_, volume, size) in cases.items():
        p = part(r, k)
        tol = 0.012 if k == "cham" else 0.002
        check(f"7 {k} volume", p["volume_mm3"] is not None and close(p["volume_mm3"], volume, tol), f"{p['volume_mm3']} vs {volume:.1f}")
        check(f"7 {k} bbox", p["bbox_mm"] is not None and bbox_is(p, size, 0.02), str(p["bbox_mm"] and p["bbox_mm"]["size"]))
    noop = await build(
        ps,
        "noop",
        {"n": {"difference": [{"box": {"size": [10, 10, 10]}}, {"translate": {"v": [50, 0, 0], "child": {"box": {"size": [5, 5, 5]}}}}]}},
    )
    print(f"  (difference that removes nothing: ok={noop.get('ok')} status={noop.get('status')} warnings={noop.get('warnings')})")


async def main() -> int:
    if "enclosure" in sys.argv[1:]:
        await item4(await new_doc("", prefix="zz-mcp-probe enclosure"))
        print(f"\n{len(FAILURES)} failure(s)")
        return 1 if FAILURES else 0
    docs = {}
    for label in ("items 1-3", "item 5", "item 6", "item 7"):
        docs[label] = await new_doc(label)
    await item1(docs["items 1-3"])
    await item2(docs["items 1-3"])
    await item3(docs["items 1-3"])
    await item4(await new_doc("", prefix="zz-mcp-probe enclosure"))
    await item5(docs["item 5"])
    await item6(docs["item 6"])
    await item7(docs["item 7"])
    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
