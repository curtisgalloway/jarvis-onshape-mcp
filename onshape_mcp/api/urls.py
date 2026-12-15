"""Parse Onshape browser URLs and fold them into tool arguments.

The user works in Onshape in a browser tab and pastes its URL. Every tool
should take that directly, so the parsing lives here and the MCP server
applies it once, in front of the per-tool handlers.

Shapes accepted (host is cad.onshape.com or an enterprise <company>.onshape.com):

    https://cad.onshape.com/documents/<did>/w/<wid>/e/<eid>   workspace
    https://cad.onshape.com/documents/<did>/v/<vid>/e/<eid>   version (read-only)
    https://cad.onshape.com/documents/<did>/m/<mid>/e/<eid>   microversion (read-only)

A query string or fragment is ignored. The element part may be absent
(a document-level URL); anything after it (``/f/<featureId>`` and so on) is
ignored too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Optional
from urllib.parse import urlsplit

_ID = re.compile(r"^[0-9a-fA-F]{24}$")
_HOST = re.compile(r"^([a-z0-9-]+\.)*onshape\.com$")

KIND_NAMES = {"w": "workspace", "v": "version", "m": "microversion"}

_EXPECTED = (
    "Expected https://cad.onshape.com/documents/<documentId>/w/<workspaceId>/e/<elementId> "
    "(or /v/<versionId> or /m/<microversionId> in place of /w/)."
)


class OnshapeUrlError(ValueError):
    """The text is not an Onshape document URL this server understands."""


@dataclass(frozen=True)
class OnshapeUrl:
    """The ids carried by an Onshape document URL."""

    document_id: str
    kind: str  # "w", "v" or "m"
    wvm_id: str
    element_id: Optional[str] = None
    host: str = "cad.onshape.com"

    @property
    def kind_name(self) -> str:
        return KIND_NAMES[self.kind]

    @property
    def is_workspace(self) -> bool:
        return self.kind == "w"

    @property
    def workspace_id(self) -> Optional[str]:
        return self.wvm_id if self.kind == "w" else None


def looks_like_url(value: Any) -> bool:
    """True when `value` is a string that starts like a web URL."""
    return isinstance(value, str) and re.match(r"^\s*https?://", value, re.I) is not None


def parse_onshape_url(url: str) -> OnshapeUrl:
    """Parse an Onshape document URL.

    Raises:
        OnshapeUrlError: with a message saying what is wrong and what is expected.
    """
    if not isinstance(url, str) or not url.strip():
        raise OnshapeUrlError(f"Empty URL. {_EXPECTED}")
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError as e:
        raise OnshapeUrlError(f"Not a valid URL ({e}). {_EXPECTED}") from e
    if parts.scheme.lower() != "https":
        raise OnshapeUrlError(f"Not an https URL: {text!r}. {_EXPECTED}")
    host = (parts.hostname or "").lower()
    if not _HOST.match(host):
        raise OnshapeUrlError(f"Not an Onshape host ({host or 'none'}). {_EXPECTED}")

    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 4 or segs[0] != "documents":
        raise OnshapeUrlError(f"Not an Onshape document URL: {text!r}. {_EXPECTED}")
    did, kind, wvm_id = segs[1], segs[2], segs[3]
    if kind not in KIND_NAMES:
        raise OnshapeUrlError(
            f"Expected /w/, /v/ or /m/ after the document id, found /{kind}/. {_EXPECTED}"
        )
    for label, value in (("document", did), (f"{KIND_NAMES[kind]}", wvm_id)):
        if not _ID.match(value):
            raise OnshapeUrlError(f"Bad {label} id {value!r} (expected 24 hex characters).")

    element_id = None
    if len(segs) >= 6 and segs[4] == "e":
        element_id = segs[5]
        if not _ID.match(element_id):
            raise OnshapeUrlError(f"Bad element id {element_id!r} (expected 24 hex characters).")
    return OnshapeUrl(did, kind, wvm_id, element_id, host)


_READ_ONLY_PREFIXES = ("get_", "list_", "find_", "search_", "describe_", "inspect_", "render_")
_READ_ONLY_NAMES = frozenset(
    {
        "measure",
        "eval_featurescript",
        "crop_image",
        "load_local_image",
        "compare_to_reference",
        "extract_drawing_dimensions",
        "open_onshape_url",
        "check_assembly_interference",
        "export_part_studio",
        "export_assembly",
    }
)


def is_read_only_tool(name: str) -> bool:
    """True for tools that never change a document.

    Anything not recognized counts as mutating, so a new tool fails safe on a
    version URL.
    """
    return name in _READ_ONLY_NAMES or name.startswith(_READ_ONLY_PREFIXES)


_ID_KEYS = ("documentId", "workspaceId", "elementId")


def apply_url(
    name: str,
    arguments: Dict[str, Any],
    required_ids: FrozenSet[str] = frozenset(_ID_KEYS),
) -> Dict[str, Any]:
    """Return `arguments` with ids filled in from a URL.

    The URL comes from `url`, or from `documentId` when that holds a URL.
    Ids the caller passed explicitly are never overridden, except a
    `documentId` that is itself the URL. `url` is removed from the result.

    Args:
        name: Tool name, to decide whether a version URL is acceptable.
        arguments: The tool's raw arguments.
        required_ids: Which of documentId/workspaceId/elementId the tool
            needs; one still missing after the fill is reported clearly.

    Raises:
        OnshapeUrlError: bad URL, a version URL given to a tool that needs a
            workspace, or an id the tool needs that the URL did not supply.
    """
    args = dict(arguments or {})
    url = args.pop("url", None)
    if looks_like_url(args.get("documentId")):
        if url is None:
            url = args["documentId"]
        args.pop("documentId")
    if url is None:
        return args

    parsed = parse_onshape_url(url)
    if not parsed.is_workspace and (
        "workspaceId" in required_ids or not is_read_only_tool(name)
    ):
        what = "changes the document" if not is_read_only_tool(name) else "needs a workspace"
        raise OnshapeUrlError(
            f"This URL is a {parsed.kind_name}, which is read-only, and {name} {what}; "
            "open the workspace in Onshape and paste that URL instead."
        )

    if not args.get("documentId"):
        args["documentId"] = parsed.document_id
    if parsed.workspace_id and not args.get("workspaceId"):
        args["workspaceId"] = parsed.workspace_id
    if parsed.element_id and not args.get("elementId"):
        args["elementId"] = parsed.element_id

    missing = [k for k in _ID_KEYS if k in required_ids and not args.get(k)]
    if missing:
        raise OnshapeUrlError(
            f"The URL does not carry {', '.join(missing)} (it has no /e/<elementId> part); "
            "open the element's tab and paste that URL, or pass the id explicitly."
        )
    return args
