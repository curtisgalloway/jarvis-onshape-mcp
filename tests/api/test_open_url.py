"""Tests for open_onshape_url, including graceful degradation on HTTP 429."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from onshape_mcp.api.open_url import open_onshape_url
from onshape_mcp.api.urls import parse_onshape_url

D, W, E = "a" * 24, "b" * 24, "c" * 24
URL = parse_onshape_url(f"https://cad.onshape.com/documents/{D}/w/{W}/e/{E}")


def _429():
    resp = MagicMock(status_code=429)
    return httpx.HTTPStatusError("429", request=MagicMock(), response=resp)


def _client(features):
    async def get(path, params=None):
        if path.endswith("/features"):
            return await features()
        if path == f"/api/v6/documents/{D}":
            return {"name": "Doc"}
        if path.endswith("/workspaces"):
            return [{"id": W, "name": "Main"}]
        if path.endswith("/elements"):
            return [{"id": E, "name": "PS", "type": "Part Studio"}]
        if "/boundingboxes" in path:
            return {"lowX": 0, "lowY": 0, "lowZ": 0, "highX": 0.01, "highY": 0.02, "highZ": 0.03}
        if path.startswith("/api/v9/parts/"):
            return [{"name": "Block", "partId": "JHD"}]
        if path.endswith("/massproperties"):
            return {"bodies": {"-all-": {"volume": [6e-6]}}}
        raise AssertionError(path)

    client = MagicMock()
    client.get = AsyncMock(side_effect=get)
    return client


@pytest.mark.asyncio
async def test_part_studio_summary():
    async def features():
        return {
            "features": [{"featureId": "f1", "name": "Sketch 1", "featureType": "newSketch"}],
            "featureStates": {"f1": {"featureStatus": "OK"}},
        }

    out = await open_onshape_url(_client(features), URL)
    assert out["document"] == "Doc" and out["workspace"] == "Main"
    assert out["element"] == {"id": E, "name": "PS", "type": "Part Studio"}
    assert out["parts"][0]["bbox_mm"]["size"] == [10.0, 20.0, 30.0]
    assert out["total_volume_mm3"] == 6000.0
    assert out["features"] == [{"name": "Sketch 1", "type": "newSketch", "status": "OK"}]
    assert "notes" not in out


@pytest.mark.asyncio
async def test_feature_list_429_degrades_without_retry():
    features = AsyncMock(side_effect=_429())
    out = await open_onshape_url(_client(features), URL)
    assert out["features"] is None
    assert out["parts"][0]["name"] == "Block"
    assert any("Feature list" in n and "429" in n for n in out["notes"])
    assert features.await_count == 1
