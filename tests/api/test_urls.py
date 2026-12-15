"""Unit tests for Onshape URL parsing and argument injection."""

import pytest

from onshape_mcp.api.urls import (
    OnshapeUrlError,
    apply_url,
    is_read_only_tool,
    looks_like_url,
    parse_onshape_url,
)

D = "a" * 24
W = "b" * 24
E = "c" * 24
BASE = "https://cad.onshape.com/documents"


class TestParse:
    def test_workspace(self):
        u = parse_onshape_url(f"{BASE}/{D}/w/{W}/e/{E}")
        assert (u.document_id, u.kind, u.wvm_id, u.element_id) == (D, "w", W, E)
        assert u.is_workspace and u.workspace_id == W

    def test_version(self):
        u = parse_onshape_url(f"{BASE}/{D}/v/{W}/e/{E}")
        assert u.kind == "v" and u.kind_name == "version"
        assert not u.is_workspace and u.workspace_id is None

    def test_microversion(self):
        u = parse_onshape_url(f"{BASE}/{D}/m/{W}/e/{E}")
        assert u.kind == "m" and u.kind_name == "microversion"

    def test_query_and_fragment_ignored(self):
        u = parse_onshape_url(f"{BASE}/{D}/w/{W}/e/{E}?renderMode=0&uiState=abc#frag")
        assert u.element_id == E

    def test_trailing_path_ignored(self):
        u = parse_onshape_url(f"{BASE}/{D}/w/{W}/e/{E}/f/xyz")
        assert u.element_id == E

    def test_enterprise_host(self):
        u = parse_onshape_url(f"https://acme.onshape.com/documents/{D}/w/{W}/e/{E}")
        assert u.host == "acme.onshape.com" and u.document_id == D

    def test_no_element(self):
        u = parse_onshape_url(f"{BASE}/{D}/w/{W}")
        assert u.element_id is None

    def test_surrounding_whitespace(self):
        assert parse_onshape_url(f"  {BASE}/{D}/w/{W}/e/{E}\n").document_id == D

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "not a url",
            f"http://cad.onshape.com/documents/{D}/w/{W}/e/{E}",
            f"https://example.com/documents/{D}/w/{W}/e/{E}",
            f"https://evilonshape.com/documents/{D}/w/{W}/e/{E}",
            f"https://cad.onshape.com/documents/{D}",
            f"https://cad.onshape.com/folders/{D}/w/{W}/e/{E}",
            f"https://cad.onshape.com/documents/{D}/x/{W}/e/{E}",
            f"https://cad.onshape.com/documents/short/w/{W}/e/{E}",
            f"https://cad.onshape.com/documents/{D}/w/{W}/e/zz",
        ],
    )
    def test_rejects(self, bad):
        with pytest.raises(OnshapeUrlError):
            parse_onshape_url(bad)

    def test_error_message_says_what_is_expected(self):
        with pytest.raises(OnshapeUrlError, match="Expected https://cad.onshape.com/documents"):
            parse_onshape_url("https://cad.onshape.com/documents")


def test_looks_like_url():
    assert looks_like_url("https://cad.onshape.com/x")
    assert looks_like_url("HTTP://x")
    assert not looks_like_url(D)
    assert not looks_like_url(None)


def test_read_only_classification():
    assert is_read_only_tool("get_parts")
    assert is_read_only_tool("describe_part_studio")
    assert is_read_only_tool("export_part_studio")
    assert not is_read_only_tool("create_extrude")
    assert not is_read_only_tool("some_future_tool")


class TestApplyUrl:
    URL = f"{BASE}/{D}/w/{W}/e/{E}"

    def test_url_argument_fills_ids(self):
        out = apply_url("create_extrude", {"url": self.URL, "depth": 5})
        assert out == {"documentId": D, "workspaceId": W, "elementId": E, "depth": 5}

    def test_document_id_as_url(self):
        out = apply_url("get_parts", {"documentId": self.URL})
        assert (out["documentId"], out["workspaceId"], out["elementId"]) == (D, W, E)

    def test_explicit_ids_win(self):
        out = apply_url("get_parts", {"url": self.URL, "workspaceId": "w2", "elementId": "e2"})
        assert out["workspaceId"] == "w2" and out["elementId"] == "e2"
        assert out["documentId"] == D

    def test_no_url_leaves_arguments_alone(self):
        args = {"documentId": D, "workspaceId": W}
        assert apply_url("get_parts", args) == args

    def test_input_not_mutated(self):
        args = {"url": self.URL}
        apply_url("get_parts", args)
        assert args == {"url": self.URL}

    def test_version_blocks_mutating_tool(self):
        with pytest.raises(OnshapeUrlError, match="version.*open the workspace"):
            apply_url("create_extrude", {"url": f"{BASE}/{D}/v/{W}/e/{E}"})

    def test_microversion_blocks_mutating_tool(self):
        with pytest.raises(OnshapeUrlError, match="microversion"):
            apply_url("delete_feature", {"url": f"{BASE}/{D}/m/{W}/e/{E}"})

    def test_version_ok_for_read_tool_without_workspace(self):
        out = apply_url(
            "get_document", {"url": f"{BASE}/{D}/v/{W}/e/{E}"}, frozenset({"documentId"})
        )
        assert out["documentId"] == D and "workspaceId" not in out

    def test_version_blocks_read_tool_needing_workspace(self):
        with pytest.raises(OnshapeUrlError, match="needs a workspace"):
            apply_url("get_parts", {"url": f"{BASE}/{D}/v/{W}/e/{E}"})

    def test_missing_element_reported(self):
        with pytest.raises(OnshapeUrlError, match="elementId"):
            apply_url("get_parts", {"url": f"{BASE}/{D}/w/{W}"})

    def test_bad_url_reported(self):
        with pytest.raises(OnshapeUrlError):
            apply_url("get_parts", {"url": "https://example.com/"})
