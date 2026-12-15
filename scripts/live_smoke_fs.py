"""Live smoke for sketch ANGLE/MIDPOINT constraints and write_featurescript_feature.

Run (credentials come from 1Password through op-go; nothing is printed):

    op-go run --env-file .env -- uv run python scripts/live_smoke_fs.py [section ...]

Sections: sketch, edit, fs. With no argument all of them run. Each
section creates its own "zz-mcp-probe" document, because the API key cannot
delete documents.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from onshape_mcp import server  # noqa: E402


async def call(name, args):
    out = await server.call_tool(name, args)
    text = out[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def new_doc(label):
    """Reuse the newest document with this probe name; create one otherwise.

    The API key cannot delete documents, so every fresh one is permanent.
    """
    name = f"zz-mcp-probe {label}"
    found = await server.call_tool("find_my_documents", {"query": name})
    for line in found[0].text.splitlines():
        if line.strip().startswith("ID:"):
            did = line.split("ID:", 1)[1].strip()
            doc = await server.client.get(f"/api/v9/documents/{did}")
            wid = doc["defaultWorkspace"]["id"]
            els = await server.client.get(
                f"/api/v9/documents/d/{did}/w/{wid}/elements",
                params={"elementType": "PARTSTUDIO"},
            )
            if els:
                return did, wid, els[0]["id"]
    d = await call("create_document", {"name": name})
    return d["document_id"], d["workspace_id"], d["part_studio_id"]


async def features(did, wid, eid):
    return await call(
        "get_features", {"documentId": did, "workspaceId": wid, "elementId": eid}
    )


def show(title, obj):
    print(f"--- {title}")
    print(obj if isinstance(obj, str) else json.dumps(obj, indent=1, default=str)[:2500])


async def sketch(did, wid, eid, name, entities, constraints):
    return await call(
        "create_sketch",
        {
            "documentId": did,
            "workspaceId": wid,
            "elementId": eid,
            "name": name,
            "plane": "Top",
            "entities": entities,
            "constraints": constraints,
        },
    )


async def measure(did, wid, eid, label, entities, constraints):
    """Sketch, extrude 5 mm, print the volume and the side faces' origins (m), then delete both.

    A solved constraint shows up as geometry: the volume and face positions are where the
    constraint puts the points, not where the seeds were.
    """
    args = {"documentId": did, "workspaceId": wid, "elementId": eid}
    r = await sketch(did, wid, eid, label, entities, constraints)
    box = None
    ex = None
    if r.get("status") == "OK":
        ex = await call("create_extrude", {**args, "name": "probe", "sketchFeatureId": r["feature_id"], "depth": 5})
        mass = await call("get_mass_properties", args)
        vol = mass["bodies"]["-all-"]["volume"][0] * 1e9
        det = await server.call_tool("get_body_details", args)
        faces = [ln.strip() for ln in det[0].text.splitlines() if "Face" in ln and "normal=(0.0000, 0.0000" not in ln]
        box = {"volume_mm3": round(vol, 1), "side_faces": faces}
    print(f"{label}\n    sketch {r.get('status')} {r.get('error_message') or ''}")
    if box is not None:
        print("    volume mm3", box["volume_mm3"])
        for f in box["side_faces"]:
            print("   ", f)
    if ex and ex.get("feature_id"):
        await call("delete_feature", {**args, "featureId": ex["feature_id"]})
    await call("delete_feature", {**args, "featureId": r["feature_id"]})
    return r.get("status")


def pin_origin(point):
    """Pin a point to the Part Studio origin (the sketch plane is Top)."""
    return [
        {"type": "DISTANCE", "entities": ["ext:IB", point], "direction": "HORIZONTAL", "value": "0 mm"},
        {"type": "DISTANCE", "entities": ["ext:IB", point], "direction": "VERTICAL", "value": "0 mm"},
    ]


async def sec_sketch():
    """ANGLE and MIDPOINT must solve AND move geometry, not just be accepted."""
    did, wid, eid = await new_doc("sketch constraints")

    def triangle(flags, seed_end):
        ents = [
            {"type": "line", "id": "h", "start": [0, 0], "end": [40, 0]},
            {"type": "line", "id": "s", "start": [0, 0], "end": seed_end},
            {"type": "line", "id": "t", "start": [40, 0], "end": seed_end},
        ]
        cons = [
            {"type": "HORIZONTAL", "entity": "h"},
            *pin_origin("h.start"),
            {"type": "COINCIDENT", "entities": ["h.start", "s.start"]},
            {"type": "COINCIDENT", "entities": ["h.end", "t.start"]},
            {"type": "COINCIDENT", "entities": ["s.end", "t.end"]},
            {"type": "DISTANCE", "entities": ["h.start", "h.end"], "value": "40 mm"},
            {"type": "DISTANCE", "entities": ["s.start", "s.end"], "value": "40 mm"},
            {"type": "ANGLE", "entities": ["h", "s"], "value": "30 deg", **flags},
        ]
        return ents, cons

    # Both lines are 40 mm and meet at the origin, so the free end of s is
    # (34.641, +-20) or (-34.641, +-20). The seed is 45 degrees up and right.
    for label, flags in [
        ("ANGLE 30 default (ccw, aligned): expect y max 20", {}),
        ("ANGLE 30 clockwise: expect y min -20", {"clockwise": True}),
        ("ANGLE 30 aligned=false: expect x min -34.6, y max 20", {"aligned": False}),
    ]:
        ents, cons = triangle(flags, [28, 28])
        await measure(did, wid, eid, label, ents, cons)

    ents = [
        {"type": "line", "id": "dc", "start": [0, 0], "end": [40, 20], "construction": True},
        {"type": "line", "id": "m", "start": [5, 5], "end": [35, 5]},
        {"type": "line", "id": "r", "start": [35, 5], "end": [0, 0]},
        {"type": "line", "id": "q", "start": [0, 0], "end": [5, 5]},
    ]
    cons = [
        *pin_origin("dc.start"),
        {"type": "DISTANCE", "entities": ["ext:IB", "dc.end"], "direction": "HORIZONTAL", "value": "40 mm"},
        {"type": "DISTANCE", "entities": ["ext:IB", "dc.end"], "direction": "VERTICAL", "value": "20 mm"},
        {"type": "HORIZONTAL", "entity": "m"},
        {"type": "DISTANCE", "entities": ["m.start", "m.end"], "value": "30 mm"},
        {"type": "COINCIDENT", "entities": ["m.end", "r.start"]},
        {"type": "COINCIDENT", "entities": ["r.end", "q.start"]},
        {"type": "COINCIDENT", "entities": ["q.end", "m.start"]},
        {"type": "COINCIDENT", "entities": ["q.start", "dc.start"]},
        {"type": "MIDPOINT", "entities": ["m.start", "dc"]},
    ]
    await measure(did, wid, eid, "MIDPOINT m.start of dc: expect bbox x 0..50, y 0..10 (seed would give 35 x 5)", ents, cons)


class FeaturesCache:
    """Serve edit_sketch's single GET of the feature list from the last POST.

    Onshape rate limits GET .../features per day for this API key; the POST
    response already carries the sketch as stored, which is all edit_sketch
    reads. Everything else passes through to the real client.
    """

    def __init__(self, client):
        self.client = client
        self.feature = None
        self._get, self._post = client.get, client.post
        client.get, client.post = self.get, self.post

    async def post(self, path, *a, **kw):
        out = await self._post(path, *a, **kw)
        if path.endswith("/features") and isinstance(out, dict) and out.get("feature"):
            self.feature = out["feature"]
        return out

    async def get(self, path, *a, **kw):
        if path.endswith("/features") and self.feature is not None:
            return {"features": [self.feature], "featureStates": {}}
        return await self._get(path, *a, **kw)

    def close(self):
        self.client.get, self.client.post = self._get, self._post


async def faces(did, wid, eid):
    """One line per planar face: outward axis and origin in mm."""
    out = await server.call_tool(
        "list_entities", {"documentId": did, "workspaceId": wid, "elementId": eid}
    )
    lines = []
    for body in json.loads(out[0].text).get("bodies", []):
        for f in body.get("faces", []):
            o = [round(v * 1000, 2) for v in f["origin"]]
            lines.append(f"{f.get('description')}  origin mm {o}")
    return lines


async def sec_edit():
    """edit_sketch on coordinate-first ids, plus ext:IB distances, solved live."""
    did, wid, eid = await new_doc("edit sketch")
    args = {"documentId": did, "workspaceId": wid, "elementId": eid}
    cache = FeaturesCache(server.client)
    try:
        r = await call("create_sketch", {**args, "name": "dotted", "plane": "Top", "entities": [
            {"type": "rectangle", "corner1": [0, 0], "corner2": [30, 20]},
        ]})
        print("create_sketch", r.get("status"), r.get("error_message"))
        ids = [e.get("entityId") for e in cache.feature["entities"]]
        print("entity ids", ids)
        bottom = next(i for i in ids if i.endswith(".bottom"))
        r2 = await call("edit_sketch", {**args, "sketchFeatureId": r["feature_id"], "addConstraints": [
            {"id": "w", "type": "DISTANCE", "entities": [f"{bottom}.start", f"{bottom}.end"],
             "direction": "HORIZONTAL", "value": "50 mm"},
            {"id": "x0", "type": "DISTANCE", "entities": ["ext:IB", f"{bottom}.start"],
             "direction": "HORIZONTAL", "value": "10 mm"},
            {"id": "y0", "type": "DISTANCE", "entities": ["ext:IB", f"{bottom}.start"],
             "direction": "VERTICAL", "value": "7 mm"},
        ]})
        print("edit_sketch", {k: r2.get(k) for k in ("ok", "status", "error_message", "added_constraint_ids")})
        ex = await call("create_extrude", {**args, "name": "probe", "sketchFeatureId": r["feature_id"], "depth": 5})
        print("extrude", ex.get("status"))
        for ln in await faces(did, wid, eid):
            print("   ", ln)
        print("expect x from 10 to 60 and the bottom edge at y=7 (the height was never dimensioned, so the top edge stays at its seed y=20)")
        await call("delete_feature", {**args, "featureId": ex["feature_id"]})
        await call("delete_feature", {**args, "featureId": r["feature_id"]})
    finally:
        cache.close()


PRELUDE = (
    "FeatureScript 2931;\n"
    'import(path : "onshape/std/geometry.fs", version : "2931.0");\n'
)


def fs_source(feature_type, annotated, body, extra_params=""):
    """A custom feature taking a boolean `flag` and a length `len`."""
    note_flag = '    annotation { "Name" : "Flag" }\n' if annotated else ""
    note_len = '    annotation { "Name" : "Len" }\n' if annotated else ""
    return (
        PRELUDE
        + f'annotation {{ "Feature Type Name" : "{feature_type}" }}\n'
        + f"export const {feature_type} = defineFeature(function(context is Context, id is Id, definition is map)\n"
        + "    precondition\n    {\n"
        + note_flag
        + "        definition.flag is boolean;\n"
        + note_len
        + "        isLength(definition.len, LENGTH_BOUNDS);\n"
        + extra_params
        + "    }\n    {\n"
        + body
        + "\n    });\n"
    )


async def fs_call(did, wid, eid, feature_type, source, parameters, **extra):
    r = await call("write_featurescript_feature", {
        "documentId": did, "workspaceId": wid, "elementId": eid,
        "featureType": feature_type, "featureScript": source,
        "featureName": feature_type, "parameters": parameters, **extra,
    })
    keys = ("ok", "status", "error_message", "rolled_back", "rollback_errors", "feature_id")
    print({k: r.get(k) for k in keys} if isinstance(r, dict) else r)
    if isinstance(r, dict) and r.get("error_message") and "SAW" in str(r["error_message"]):
        print("   ", str(r["error_message"])[-120:])
    return r


async def sec_fs():
    did, wid, eid = await new_doc("featurescript")
    params = [
        {"id": "flag", "type": "boolean", "value": True},
        {"id": "len", "type": "quantity", "value": "12 mm"},
    ]
    # Throws unless flag is the boolean true, so OK means it bound.
    body = (
        '        if (definition.flag != true)\n'
        '            throw regenError("flag did not bind: " ~ toString(definition.flag));\n'
        '        opPlane(context, id + "p", {"plane" : plane(vector(0, 0, definition.len), vector(0, 0, 1), vector(1, 0, 0))});'
    )
    for annotated in (False, True):
        print(f"--- boolean, annotated={annotated}")
        await fs_call(did, wid, eid, "boolProbe", fs_source("boolProbe", annotated, body), params, keepFailed=True)

    # Which Python values bind as which boolean? The feature throws unless
    # definition.flag is exactly the expected boolean, so status OK means the
    # value bound that way (the Part Studio evaluation endpoint that would
    # show the value directly is rate limited, so this avoids it).
    def expecting(want):
        return (
            f'        if (definition.flag != {want})\n'
            '            throw regenError("flag is not the expected boolean");\n'
            '        opPlane(context, id + "p", {"plane" : plane(vector(0, 0, definition.len), vector(0, 0, 1), vector(1, 0, 0))});'
        )

    for value, want in [
        (True, "true"), (False, "false"), ("true", "true"), ("false", "false"),
        (1, "true"), (0, "false"),
    ]:
        print(f"--- value {value!r}, expect it to bind as {want}")
        await fs_call(
            did, wid, eid, "boolSeen", fs_source("boolSeen", True, expecting(want)),
            [{"id": "flag", "type": "boolean", "value": value},
             {"id": "len", "type": "quantity", "value": "12 mm"}],
            keepFailed=False,
        )

    # Item 2: arithmetic on bound quantity fields, repeated to catch an
    # intermittent failure. Throws unless every expression came out as 15 mm.
    arith = (
        '        const a = definition.len + 3 * millimeter;\n'
        '        const b = vector(definition.len, definition.len) + vector(3 * millimeter, 3 * millimeter);\n'
        '        const c = definition.len * 2 - 9 * millimeter;\n'
        '        if (abs(a - 15 * millimeter) > 1e-9 * meter || abs(b[0] - 15 * millimeter) > 1e-9 * meter\n'
        '            || abs(b[1] - 15 * millimeter) > 1e-9 * meter || abs(c - 15 * millimeter) > 1e-9 * meter)\n'
        '            throw regenError("quantity arithmetic wrong");\n'
        '        opPlane(context, id + "p", {"plane" : plane(vector(0, 0, a), vector(0, 0, 1), vector(1, 0, 0))});'
    )
    for i in range(5):
        print(f"--- quantity arithmetic, run {i}")
        await fs_call(
            did, wid, eid, "arithProbe", fs_source("arithProbe", i % 2 == 0, arith),
            [{"id": "flag", "type": "boolean", "value": True},
             {"id": "len", "type": "quantity", "value": "12 mm"}],
        )

    # Rollback: build a body, then fail. Count bodies before and after.
    failing = (
        '        fCuboid(context, id + "box", {"corner1" : vector(0, 0, 0) * millimeter, "corner2" : vector(10, 10, 10) * millimeter});\n'
        '        throw regenError("deliberate failure after building geometry");'
    )
    src = fs_source("failProbe", True, failing).replace(
        PRELUDE, PRELUDE + 'import(path : "onshape/std/cuboid.fs", version : "2931.0");\n'
    )

    async def n_bodies():
        out = await server.call_tool(
            "list_entities", {"documentId": did, "workspaceId": wid, "elementId": eid}
        )
        try:
            return len(json.loads(out[0].text).get("bodies", []))
        except ValueError:
            return out[0].text[:200]

    print("--- rollback; bodies before:", await n_bodies())
    await fs_call(did, wid, eid, "failProbe", src, params)
    print("bodies after the default (rolled back) call:", await n_bodies())
    r = await fs_call(did, wid, eid, "failProbe", src, params, keepFailed=True)
    print("bodies after keepFailed=true:", await n_bodies())
    if isinstance(r, dict) and r.get("feature_id"):
        await call("delete_feature", {
            "documentId": did, "workspaceId": wid, "elementId": eid,
            "featureId": r["feature_id"],
        })
        print("bodies after deleting the kept feature by hand:", await n_bodies())


async def main():
    which = sys.argv[1:] or ["sketch", "fs"]
    for w in which:
        await globals()[f"sec_{w}"]()


if __name__ == "__main__":
    asyncio.run(main())
