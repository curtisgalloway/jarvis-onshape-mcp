"""Live check for URL arguments and the open_onshape_url tool.

Creates one scratch document named "zz-mcp-probe url ..." (the API key cannot
delete documents), builds a small block through tools that are given a pasted
browser URL instead of ids, then prints open_onshape_url's output.

Usage:
    op-go run --env-file .env -- uv run python scripts/live_open_url.py 2>err.log
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from onshape_mcp import server  # noqa: E402


async def call(name: str, args: dict) -> dict | str:
    out = await server.call_tool(name, args)
    text = out[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def main() -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    doc = await call("create_document", {"name": f"zz-mcp-probe url {stamp}"})
    url = (
        f"https://cad.onshape.com/documents/{doc['document_id']}"
        f"/w/{doc['workspace_id']}/e/{doc['part_studio_id']}?renderMode=0"
    )
    print("pasted URL form: https://cad.onshape.com/documents/<did>/w/<wid>/e/<eid>?renderMode=0")

    sketch = await call(
        "create_sketch_rectangle",
        {"url": url, "plane": "Top", "corner1": [0, 0], "corner2": [40, 20]},
    )
    print("create_sketch_rectangle ok:", sketch.get("ok") if isinstance(sketch, dict) else sketch)
    extrude = await call(
        "create_extrude",
        {"documentId": url, "sketchFeatureId": sketch["feature_id"], "depth": 10},
    )
    print("create_extrude ok:", extrude.get("ok") if isinstance(extrude, dict) else extrude)

    version_url = url.replace("/w/", "/v/")
    refused = await call("create_extrude", {"url": version_url, "sketchFeatureId": "x", "depth": 1})
    print("version URL on a mutating tool:", refused)

    opened = await call("open_onshape_url", {"url": url})
    print("open_onshape_url:")
    print(json.dumps(opened, indent=2) if isinstance(opened, dict) else opened)
    return 0 if isinstance(extrude, dict) and extrude.get("ok") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
