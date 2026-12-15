"""build_part orchestration: paths that never reach the network."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from onshape_mcp.api.build_part import BuildPartManager, parse_binding


def manager():
    client = MagicMock()
    client.get = AsyncMock(side_effect=AssertionError("no API call expected"))
    client.post = AsyncMock(side_effect=AssertionError("no API call expected"))
    return BuildPartManager(client, MagicMock())


def test_parse_binding():
    assert parse_binding("x\n// build_part feature id: FAbc_0\n") == "FAbc_0"
    assert parse_binding("// build_part feature id: pending\n") is None
    assert parse_binding("no binding") is None


@pytest.mark.asyncio
async def test_invalid_tree_makes_no_api_call():
    r = await manager().build(
        "d", "w", "e", "n", {}, {"x": {"box": {"size": ["nope", 1, 1]}}}
    )
    assert r["ok"] is False and r["status"] == "INVALID"
    assert r["error"]["node_path"] == "parts.x/box"


@pytest.mark.asyncio
async def test_dry_run_returns_source_without_api_call():
    r = await manager().build(
        "d", "w", "e", "n", {}, {"x": {"box": {"size": [1, 1, 1]}}}, dry_run=True
    )
    assert r["ok"] is True and r["status"] == "DRY_RUN"
    assert "fCuboid" in r["feature_script"]
    assert r["parts"] == [{"name": "x"}]
