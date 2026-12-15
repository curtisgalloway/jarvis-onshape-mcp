"""Orchestration for the `build_part` tool: compile a CSG tree, upload it as a
Feature Studio, instantiate (or update) the Part Studio feature, and report
what came out.

The generator itself is pure and lives in `onshape_mcp/csg/`. This module owns
every network call. It reuses CustomFeatureManager's lower-level methods
(create_feature_studio, upload_fs_source, get_featurespecs,
instantiate_custom_feature's namespace format) without modifying them.

Rebuild in place: a build `name` maps to a Feature Studio element called
`build_part: <name>`. The feature's id is recorded in a trailing comment of
the uploaded source, so a rebuild finds its feature with one cheap GET of the
Feature Studio instead of listing the Part Studio's features (that endpoint
is heavily rate limited on shared API keys).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from ..csg import BuildError, compile_parts, parse_node_error
from .client import OnshapeClient
from .custom_features import DEFAULT_FS_VERSION, CustomFeatureManager, _build_namespace
from .feature_apply import FeatureApplyResult, _unwrap_fsvalue, apply_feature_and_check

STUDIO_PREFIX = "build_part: "
ERROR_MARKER = "bp-error "
_BINDING_RE = re.compile(r"^// build_part feature id: (\S+)\s*$", re.M)
M_TO_MM = 1000.0
M3_TO_MM3 = 1e9


def _binding(feature_id: Optional[str]) -> str:
    return f"\n// build_part feature id: {feature_id or 'pending'}\n"


def _with_binding(source: str, feature_id: Optional[str]) -> str:
    return source.rstrip("\n") + "\n" + _binding(feature_id)


def parse_binding(source: str) -> Optional[str]:
    m = _BINDING_RE.search(source or "")
    if not m or m.group(1) == "pending":
        return None
    return m.group(1)


def _not_found(e: Exception) -> bool:
    resp = getattr(e, "response", None)
    return resp is not None and resp.status_code in (400, 404)


class BuildPartManager:
    def __init__(self, client: OnshapeClient, custom: CustomFeatureManager, shaded: Any = None):
        self.client = client
        self.custom = custom
        self.shaded = shaded

    # ---- small API helpers ------------------------------------------------

    async def _retry(self, fn, *args, **kwargs):
        """Call `fn`, waiting out short 429s (Onshape rate limiting)."""
        for attempt in range(4):
            try:
                return await fn(*args, **kwargs)
            except httpx.HTTPStatusError as e:
                resp = getattr(e, "response", None)
                if resp is None or resp.status_code != 429 or attempt == 3:
                    raise
                wait = float(resp.headers.get("retry-after", "5"))
                if wait > 30:
                    raise
                await asyncio.sleep(wait + 0.5)

    async def _find_studio(self, did: str, wid: str, name: str) -> Optional[str]:
        elements = await self._retry(
            self.client.get, f"/api/v9/documents/d/{did}/w/{wid}/elements"
        )
        want = STUDIO_PREFIX + name
        for el in elements if isinstance(elements, list) else []:
            if el.get("name") == want and el.get("elementType") == "FEATURESTUDIO":
                return el["id"]
        return None

    async def _read_source(self, did: str, wid: str, fs: str) -> str:
        resp = await self._retry(
            self.client.get, f"/api/v9/featurestudios/d/{did}/w/{wid}/e/{fs}"
        )
        return resp.get("contents") or ""

    async def _upload(self, did: str, wid: str, fs: str, source: str) -> Optional[str]:
        """Upload source; return the sourceMicroversionId, or None if it did
        not compile (no feature specs)."""
        await self._retry(self.custom.upload_fs_source, did, wid, fs, source)
        specs = await self._retry(self.custom.get_featurespecs, did, wid, fs)
        feature_specs = specs.get("featureSpecs") or []
        if not feature_specs:
            return None
        return feature_specs[0].get("sourceMicroversionId") or specs.get("sourceMicroversion")

    def _feature_payload(self, ftype: str, name: str, fs: str, mv: str, fid: Optional[str]):
        feature: Dict[str, Any] = {
            "btType": "BTMFeature-134",
            "featureType": ftype,
            "name": name,
            "namespace": _build_namespace(fs, mv),
            "suppressed": False,
            "parameters": [],
        }
        if fid:
            feature["featureId"] = fid
        return {"btType": "BTFeatureDefinitionCall-1406", "feature": feature}

    async def _apply(self, did, wid, eid, payload, fid: Optional[str]) -> FeatureApplyResult:
        return await self._retry(
            apply_feature_and_check,
            self.client,
            did,
            wid,
            eid,
            payload,
            operation="update" if fid else "create",
            feature_id=fid,
        )

    async def _eval_error(self, did, wid, eid, script: str) -> Optional[str]:
        """Run the generated body through /featurescript; return its first
        error message (or None if it ran clean or the call failed)."""
        path = f"/api/v8/partstudios/d/{did}/w/{wid}/e/{eid}/featurescript"
        try:
            resp = await self._retry(self.client.post, path, data={"script": script})
        except Exception as e:  # noqa: BLE001
            logger.debug(f"build_part eval failed: {e}")
            return None
        notices = [
            n.get("message", {}).get("message") if isinstance(n.get("message"), dict) else n.get("message")
            for n in (resp.get("notices") or [])
            if isinstance(n, dict)
        ]
        value = _unwrap_fsvalue(resp.get("result"))
        if isinstance(value, str) and value:
            return value
        notices = [str(n) for n in notices if n]
        return "; ".join(notices) or None

    async def _marker_error(self, did, wid, eid) -> Optional[str]:
        """Read the message the failed feature left in a marker body's name."""
        try:
            parts = await self._retry(self.client.get, f"/api/v9/parts/d/{did}/w/{wid}/e/{eid}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"build_part marker read failed: {e}")
            return None
        for p in parts if isinstance(parts, list) else []:
            name = p.get("name") or ""
            if name.startswith(ERROR_MARKER):
                return name[len(ERROR_MARKER):]
        return None

    async def _delete_quietly(self, path: str) -> None:
        try:
            await self._retry(self.client.delete, path)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"build_part cleanup {path} failed: {e}")

    # ---- the tool ---------------------------------------------------------

    async def build(
        self,
        document_id: str,
        workspace_id: str,
        element_id: str,
        name: str,
        params: Optional[Dict[str, Any]],
        parts: Dict[str, Any],
        *,
        render: bool = True,
        dry_run: bool = False,
        keep_failed: bool = False,
        fs_version: str = DEFAULT_FS_VERSION,
    ) -> Dict[str, Any]:
        did, wid, eid = document_id, workspace_id, element_id
        try:
            compiled = compile_parts(name, params, parts, fs_version)
        except BuildError as e:
            return {
                "ok": False,
                "status": "INVALID",
                "stage": "validate",
                "name": name,
                "error": {"node_path": e.path, "message": e.message},
                "note": "rejected before any API call; nothing changed",
            }
        if dry_run:
            return {
                "ok": True,
                "status": "DRY_RUN",
                "name": name,
                "parts": [{"name": p} for p in compiled.part_names],
                "feature_script": _with_binding(compiled.source, None),
                "op_paths": {str(k): v for k, v in compiled.op_paths.items()},
                "error": None,
            }

        # -- find or create the Feature Studio, and the bound feature id --
        fs = await self._find_studio(did, wid, name)
        created_studio = fs is None
        prev_source: Optional[str] = None
        prev_fid: Optional[str] = None
        if fs is None:
            fs = await self._retry(
                self.custom.create_feature_studio, did, wid, STUDIO_PREFIX + name
            )
        else:
            prev_source = await self._read_source(did, wid, fs)
            prev_fid = parse_binding(prev_source)

        new_source = _with_binding(compiled.source, prev_fid)
        mv = await self._upload(did, wid, fs, new_source)
        if mv is None:
            detail = await self._eval_error(did, wid, eid, compiled.eval_script)
            await self._rollback_source(did, wid, fs, prev_source, created_studio)
            return {
                "ok": False,
                "status": "COMPILE_ERROR",
                "stage": "compile",
                "name": name,
                "error": {
                    "node_path": None,
                    "message": "generated FeatureScript did not compile"
                    + (f": {detail}" if detail else ""),
                },
                "rolled_back": True,
            }

        payload = self._feature_payload(compiled.feature_type, name, fs, mv, prev_fid)
        result: Optional[FeatureApplyResult] = None
        if prev_fid:
            try:
                result = await self._apply(did, wid, eid, payload, prev_fid)
            except httpx.HTTPStatusError as e:
                if not _not_found(e):
                    raise
                prev_fid = None  # the feature was deleted by hand; make a new one
                payload = self._feature_payload(compiled.feature_type, name, fs, mv, None)
        if result is None:
            result = await self._apply(did, wid, eid, payload, None)
        fid = result.feature_id

        if not result.ok:
            return await self._failed(
                compiled, did, wid, eid, fs, name, result, prev_source, prev_fid,
                created_studio, keep_failed,
            )

        # First build: record the feature id in the source for later rebuilds.
        if prev_fid is None:
            mv2 = await self._upload(did, wid, fs, _with_binding(compiled.source, fid))
            if mv2:
                payload = self._feature_payload(compiled.feature_type, name, fs, mv2, fid)
                result = await self._apply(did, wid, eid, payload, fid)

        warnings: List[str] = []
        if result.status in ("INFO", "WARNING") or not result.ok:
            hint = (
                f" (check difference nodes: {', '.join(compiled.diff_paths)})"
                if compiled.diff_paths
                else ""
            )
            warnings.append(
                f"Onshape reported {result.status} on the feature; a difference may have "
                f"subtracted nothing{hint}"
            )
        reply: Dict[str, Any] = {
            "ok": True,
            "status": result.status,
            "feature_id": fid,
            "name": name,
            "feature_studio_id": fs,
            "rebuilt": not created_studio and prev_fid is not None,
            "parts": await self._measure(did, wid, eid, compiled.part_names, warnings),
            "warnings": warnings,
            "error": None,
        }
        if render and self.shaded is not None:
            try:
                views = await self.shaded.render_part_studio_views(
                    did, wid, eid, views=["iso", "top"], width=900, height=700
                )
                reply["images"] = [{"view": v.view, "image_id": v.image_id} for v in views]
            except Exception as e:  # noqa: BLE001
                warnings.append(f"render failed: {e}")
        return reply

    # ---- failure handling -------------------------------------------------

    async def _rollback_source(self, did, wid, fs, prev_source, created_studio) -> None:
        if created_studio:
            await self._delete_quietly(f"/api/v9/elements/d/{did}/w/{wid}/e/{fs}")
        elif prev_source:
            await self._upload(did, wid, fs, prev_source)

    async def _failed(
        self, compiled, did, wid, eid, fs, name, result, prev_source, prev_fid,
        created_studio, keep_failed,
    ) -> Dict[str, Any]:
        message = await self._marker_error(did, wid, eid)
        status = "ERROR" if message is not None else result.status
        if message is None:
            message = await self._eval_error(did, wid, eid, compiled.eval_script)
        located = parse_node_error(message or "") or parse_node_error(result.error_message or "")
        node_path, text = located if located else (None, message or result.error_message or "feature failed")
        reply: Dict[str, Any] = {
            "ok": False,
            "status": status,
            "stage": "regen",
            "feature_id": result.feature_id,
            "name": name,
            "error": {"node_path": node_path, "message": text},
        }
        if keep_failed:
            reply["rolled_back"] = False
            reply["note"] = "kept the failed feature for debugging (keep_failed)"
            return reply
        if prev_fid and prev_source:
            mv = await self._upload(did, wid, fs, prev_source)
            if mv:
                payload = self._feature_payload(compiled.feature_type, name, fs, mv, prev_fid)
                await self._apply(did, wid, eid, payload, prev_fid)
            reply["rolled_back"] = True
            reply["note"] = "restored the previous source; the part is as it was before this call"
        else:
            await self._delete_quietly(
                f"/api/v9/partstudios/d/{did}/w/{wid}/e/{eid}/features/featureid/{result.feature_id}"
            )
            if created_studio:
                await self._delete_quietly(f"/api/v9/elements/d/{did}/w/{wid}/e/{fs}")
            reply["rolled_back"] = True
            reply["note"] = "deleted the failed feature; nothing was left behind"
        return reply

    # ---- measuring --------------------------------------------------------

    async def _measure(self, did, wid, eid, part_names: List[str], warnings: List[str]):
        parts = await self._retry(self.client.get, f"/api/v9/parts/d/{did}/w/{wid}/e/{eid}")
        by_name: Dict[str, List[Dict[str, Any]]] = {}
        for p in parts if isinstance(parts, list) else []:
            by_name.setdefault(p.get("name"), []).append(p)
        out: List[Dict[str, Any]] = []
        for pname in part_names:
            matches = by_name.get(pname, [])
            if not matches:
                warnings.append(f"part {pname!r} not found in the Part Studio after the build")
                out.append({"name": pname, "volume_mm3": None, "bbox_mm": None})
                continue
            if len(matches) > 1:
                warnings.append(
                    f"part {pname!r} came out as {len(matches)} separate solids (not merged)"
                )
            volume = 0.0
            lo = [float("inf")] * 3
            hi = [float("-inf")] * 3
            for p in matches:
                pid = p["partId"]
                base = f"/api/v9/parts/d/{did}/w/{wid}/e/{eid}/partid/{pid}"
                mp = await self._retry(self.client.get, base + "/massproperties")
                body = next(iter((mp.get("bodies") or {}).values()), {})
                vol = body.get("volume") or [0, 0, 0]
                volume += vol[1] * M3_TO_MM3
                bb = await self._retry(
                    self.client.get, base + "/boundingboxes", params={"tight": "true"}
                )
                for k, axis in enumerate("XYZ"):
                    lo[k] = min(lo[k], bb[f"low{axis}"] * M_TO_MM)
                    hi[k] = max(hi[k], bb[f"high{axis}"] * M_TO_MM)
            out.append(
                {
                    "name": pname,
                    "volume_mm3": round(volume, 3),
                    "bbox_mm": {
                        "min": [round(v, 4) for v in lo],
                        "max": [round(v, 4) for v in hi],
                        "size": [round(h - lo_v, 4) for lo_v, h in zip(lo, hi)],
                    },
                }
            )
        return out


def reply_json(reply: Dict[str, Any]) -> str:
    return json.dumps(reply, indent=2, default=str)
