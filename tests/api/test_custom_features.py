"""Unit tests for write_featurescript_feature: boolean binding and rollback.

A fake client records every call, so no network is involved.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from onshape_mcp.api.custom_features import CustomFeatureManager, _to_onshape_parameter

DID, WID, PS = "did", "wid", "ps"


class FakeClient:
    """Answers the endpoints CustomFeatureManager touches."""

    def __init__(self, feature_status: str = "OK", specs: bool = True,
                 delete_studio_fails: bool = False):
        self.feature_status = feature_status
        self.specs = specs
        self.delete_studio_fails = delete_studio_fails
        self.deleted: List[str] = []
        self.posted: List[Dict[str, Any]] = []

    async def post(self, path: str, data: Dict[str, Any] = None, **_):
        if path.endswith("/features"):
            self.posted.append(data)
            return {
                "feature": {"featureId": "F1", "name": "n", "featureType": "t"},
                "featureState": {"featureStatus": self.feature_status},
            }
        if "/featurestudios/" in path and "/e/" in path:
            return {"microversionId": "mv"}
        return {"id": "FS1"}

    async def get(self, path: str, params: Dict[str, Any] = None):
        if path.endswith("/featurespecs"):
            if not self.specs:
                return {"featureSpecs": [], "libraryVersion": 1}
            return {"featureSpecs": [{"featureType": "t", "sourceMicroversionId": "m1"}],
                    "libraryVersion": 1}
        return {"features": [], "featureStates": {}}

    async def delete(self, path: str, params: Dict[str, Any] = None):
        if self.delete_studio_fails and "/elements/" in path:
            raise RuntimeError("403 Access denied")
        self.deleted.append(path)
        return {}


def run(client: FakeClient, **kwargs):
    manager = CustomFeatureManager(client)
    return asyncio.run(manager.apply_featurescript_feature(
        DID, WID, PS, feature_type="t", feature_script="FeatureScript 1;",
        feature_name="n", **kwargs))


# ---- boolean parameters ---------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (True, True), (False, False), ("true", True), ("false", False),
    ("False", False), (" TRUE ", True), (1, True), (0, False), (None, False),
])
def test_boolean_values(value, expected):
    p = _to_onshape_parameter({"id": "flag", "type": "boolean", "value": value})
    assert p["btType"] == "BTMParameterBoolean-144"
    assert p["parameterId"] == "flag"
    assert p["value"] is expected


def test_boolean_rejects_unrecognized_string():
    with pytest.raises(ValueError, match="unrecognized string"):
        _to_onshape_parameter({"id": "flag", "type": "boolean", "value": "maybe"})


# ---- rollback -------------------------------------------------------------

def test_success_keeps_feature_and_studio():
    client = FakeClient("OK")
    out = run(client)
    assert out["apply_result"].ok
    assert out["rolled_back"] is False
    assert client.deleted == []


def test_error_rolls_back_feature_then_studio():
    client = FakeClient("ERROR")
    out = run(client)
    assert not out["apply_result"].ok
    assert out["rolled_back"] is True
    assert out["feature_studio_deleted"] is True
    assert out["rollback_errors"] == []
    assert client.deleted == [
        f"/api/v9/partstudios/d/{DID}/w/{WID}/e/{PS}/features/featureid/F1",
        f"/api/v9/elements/d/{DID}/w/{WID}/e/FS1",
    ]


def test_keep_failed_leaves_everything():
    client = FakeClient("ERROR")
    out = run(client, keep_failed=True)
    assert not out["apply_result"].ok
    assert out["rolled_back"] is False
    assert client.deleted == []


def test_studio_delete_failure_is_reported_not_raised():
    client = FakeClient("ERROR", delete_studio_fails=True)
    out = run(client)
    assert out["rolled_back"] is True
    assert out["feature_studio_deleted"] is False
    assert "delete Feature Studio FS1" in out["rollback_errors"][0]


def test_warning_is_not_rolled_back():
    client = FakeClient("WARNING")
    out = run(client)
    assert out["rolled_back"] is False
    assert client.deleted == []


def test_compile_failure_deletes_studio():
    client = FakeClient(specs=False)
    with pytest.raises(RuntimeError, match="empty feature spec"):
        run(client)
    assert client.deleted == [f"/api/v9/elements/d/{DID}/w/{WID}/e/FS1"]


def test_compile_failure_keep_failed_leaves_studio():
    client = FakeClient(specs=False)
    with pytest.raises(RuntimeError):
        run(client, keep_failed=True)
    assert client.deleted == []
