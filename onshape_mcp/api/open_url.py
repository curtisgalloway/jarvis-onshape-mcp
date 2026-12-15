"""Resolve a pasted Onshape URL into a compact summary of what it points at."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpx

from .client import OnshapeClient
from .urls import OnshapeUrl


def _http_note(what: str, e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 429:
            return f"{what} unavailable: Onshape rate-limited this request (HTTP 429); try again later."
        return f"{what} unavailable: HTTP {code}."
    return f"{what} unavailable: {e}"


def _element_kind(elem: Dict[str, Any]) -> str:
    """Normalize Onshape's element type to Part Studio / Assembly / other."""
    raw = str(elem.get("type") or elem.get("elementType") or "")
    key = raw.replace(" ", "").upper()
    if key == "PARTSTUDIO":
        return "Part Studio"
    if key == "ASSEMBLY":
        return "Assembly"
    return raw or "unknown"


def _bbox_mm(box: Dict[str, Any]) -> Optional[Dict[str, List[float]]]:
    try:
        lo = [box["lowX"], box["lowY"], box["lowZ"]]
        hi = [box["highX"], box["highY"], box["highZ"]]
    except (KeyError, TypeError):
        return None
    lo_mm = [round(v * 1000.0, 3) for v in lo]
    hi_mm = [round(v * 1000.0, 3) for v in hi]
    return {
        "min": lo_mm,
        "max": hi_mm,
        "size": [round(h - low, 3) for low, h in zip(lo_mm, hi_mm)],
    }


def _feature_rows(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    states = doc.get("featureStates") or {}
    rows = []
    for f in doc.get("features") or []:
        msg = f.get("message") or {}
        fid = f.get("featureId") or msg.get("featureId") or ""
        rows.append(
            {
                "name": f.get("name") or msg.get("name") or "?",
                "type": f.get("featureType") or msg.get("featureType") or f.get("btType", "?"),
                "status": (states.get(fid) or {}).get("featureStatus", "?"),
            }
        )
    return rows


async def open_onshape_url(client: OnshapeClient, parsed: OnshapeUrl) -> Dict[str, Any]:
    """Describe the document, workspace/version, element and (for a Part Studio) contents.

    Every secondary lookup degrades to a note instead of failing the call;
    only the document lookup itself is fatal. The feature list is fetched
    once, never retried.
    """
    did, k, wid = parsed.document_id, parsed.kind, parsed.wvm_id
    notes: List[str] = []
    out: Dict[str, Any] = {
        "document_id": did,
        "kind": parsed.kind_name,
        "workspace_id" if k == "w" else f"{parsed.kind_name}_id": wid,
    }

    doc = await client.get(f"/api/v6/documents/{did}")
    out["document"] = doc.get("name")

    try:
        if k == "w":
            ws = await client.get(f"/api/v6/documents/d/{did}/workspaces")
            match = next((w for w in ws if w.get("id") == wid), None)
            out["workspace"] = match.get("name") if match else None
        elif k == "v":
            versions = await client.get(f"/api/v6/documents/d/{did}/versions")
            match = next((v for v in versions if v.get("id") == wid), None)
            out["version"] = match.get("name") if match else None
    except Exception as e:  # noqa: BLE001 - degrade, do not fail the whole call
        notes.append(_http_note("Workspace/version name", e))

    if not parsed.element_id:
        notes.append("The URL has no element (/e/<elementId>); only the document was resolved.")
        out["notes"] = notes
        return out

    eid = parsed.element_id
    element: Dict[str, Any] = {"id": eid}
    try:
        elems = await client.get(f"/api/v6/documents/d/{did}/{k}/{wid}/elements")
        match = next((e for e in elems if e.get("id") == eid), None)
        if match is None:
            notes.append("Element not found in this workspace/version.")
        else:
            element["name"] = match.get("name")
            element["type"] = _element_kind(match)
    except Exception as e:  # noqa: BLE001
        notes.append(_http_note("Element name/type", e))
    out["element"] = element

    if element.get("type") != "Part Studio":
        out["notes"] = notes
        return out

    base = f"/d/{did}/{k}/{wid}/e/{eid}"
    try:
        parts = await client.get(f"/api/v9/parts{base}")
    except Exception as e:  # noqa: BLE001
        parts = []
        notes.append(_http_note("Parts", e))
    rows = []
    for p in parts:
        row: Dict[str, Any] = {"name": p.get("name"), "part_id": p.get("partId")}
        try:
            box = await client.get(f"/api/v6/parts{base}/partid/{p.get('partId')}/boundingboxes")
            row["bbox_mm"] = _bbox_mm(box)
        except Exception as e:  # noqa: BLE001
            row["bbox_mm"] = None
            notes.append(_http_note(f"Bounding box of {p.get('name')}", e))
        rows.append(row)
    out["parts"] = rows

    try:
        mass = await client.get(f"/api/v9/partstudios{base}/massproperties")
        total = (mass.get("bodies") or {}).get("-all-") or {}
        vol = (total.get("volume") or [None])[0]
        if vol is not None:
            out["total_volume_mm3"] = round(vol * 1e9, 3)
    except Exception as e:  # noqa: BLE001
        notes.append(_http_note("Mass properties", e))

    try:
        feats = await client.get(f"/api/v9/partstudios{base}/features")
        out["features"] = _feature_rows(feats)
    except Exception as e:  # noqa: BLE001
        out["features"] = None
        notes.append(_http_note("Feature list", e))

    if notes:
        out["notes"] = notes
    return out
