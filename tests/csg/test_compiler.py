"""Pure generator tests: tree in, FeatureScript and node paths out."""

import pytest

from onshape_mcp.csg import BuildError, compile_parts, parse_node_error
from onshape_mcp.csg import compiler


def build(parts, params=None):
    return compile_parts("t", params, parts, "2931")


CUBE = {
    "cube": {
        "difference": [
            {"box": {"size": [20, 20, 20]}},
            {"translate": {"v": [10, 10, 20], "child": {"hole": {"d": 10}}}},
        ]
    }
}


def test_basic_source_shape():
    c = build(CUBE)
    assert c.source.startswith("FeatureScript 2931;")
    assert 'version : "2931.0"' in c.source
    assert "fCuboid(" in c.source and "fCylinder(" in c.source
    assert "BooleanOperationType.SUBTRACTION" in c.source
    assert 'setProperty(context' in c.source and '"cube"' in c.source
    assert "definition." not in c.source  # no bound feature parameters
    assert c.feature_type.startswith("bp_t_")
    assert c.part_names == ["cube"]


def test_op_paths_map_every_node():
    c = build(CUBE)
    assert set(c.op_paths.values()) == {
        "parts.cube/difference[0]/box",
        "parts.cube/difference[1]/translate/hole",
        "parts.cube/difference[1]/translate",
        "parts.cube/difference",
    }
    assert c.diff_paths == ["parts.cube/difference"]


def test_params_baked_as_literals():
    c = build({"p": {"box": {"size": ["w", "w * 2", 5]}}}, {"w": 3})
    assert "vector(3, 6, 5) * millimeter" in c.source


def test_center_offsets_corner():
    c = build({"p": {"box": {"size": [10, 20, 30], "center": True}}})
    assert "vector((-5), (-10), (-15))" in c.source


def test_unknown_param_names_node_path():
    with pytest.raises(BuildError) as exc:
        build({"p": {"box": {"size": ["nope", 1, 1]}}})
    assert exc.value.path == "parts.p/box"
    assert "nope" in exc.value.message


@pytest.mark.parametrize(
    "tree,path_part",
    [
        ({"enclosure": {}}, "enclosure"),
        ({"box": {"size": [1, 1, 1], "bogus": 1}}, "box"),
        ({"box": {"size": [1, 1]}}, "box"),
        ({"box": {"size": [1, 0, 1]}}, "box"),
        ({"rect": {"size": [1, 1]}}, "rect"),
        ({"fillet": {"r": 1, "edges": "nope", "child": {"box": {"size": [5, 5, 5]}}}}, "fillet"),
        ({"rounded_box": {"size": [10, 10, 10], "r": 6}}, "rounded_box"),
        ({"difference": [{"box": {"size": [1, 1, 1]}}]}, "difference"),
        ({"box": {"size": [1, 1, 1]}, "sphere": {"r": 1}}, "parts.p"),
    ],
)
def test_invalid_trees_fail_with_path(tree, path_part):
    with pytest.raises(BuildError) as exc:
        build({"p": tree})
    assert path_part in exc.value.path
    assert exc.value.path.startswith("parts.p")


def test_2d_only_in_extrude_and_3d_not_in_extrude():
    with pytest.raises(BuildError):
        build({"p": {"translate": {"v": [0, 0, 0], "child": {"circle": {"r": 1}}}}})
    with pytest.raises(BuildError):
        build({"p": {"extrude": {"h": 1, "child": {"box": {"size": [1, 1, 1]}}}}})


def test_every_documented_node_compiles():
    box = {"box": {"size": [10, 10, 10]}}
    trees = [
        {"rounded_box": {"size": [20, 20, 5], "r": 2, "edges": "all"}},
        {"cylinder": {"h": 5, "d": 4, "d2": 2}},
        {"sphere": {"d": 4}},
        {"extrude": {"h": 2, "child": [{"rect": {"size": [4, 4]}}, {"circle": {"r": 1, "at": [10, 0]}}]}},
        {"extrude": {"h": 2, "center": True, "child": {"rounded_rect": {"size": [8, 6], "r": 1}}}},
        {"extrude": {"h": 2, "child": {"polygon": {"points": [[0, 0], [4, 0], [0, 4]]}}}},
        {"rotate": {"a": [90, 0, 45], "child": box}},
        {"mirror": {"normal": [1, 0, 0], "child": box}},
        {"mirror": {"normal": [0, 1, 0], "keep": True, "child": box}},
        {"union": [box, {"translate": {"v": [5, 5, 5], "child": box}}]},
        {"intersection": [box, {"sphere": {"r": 6}}]},
        {"fillet": {"r": 1, "edges": "top_outer", "child": box}},
        {"chamfer": {"d": 1, "edges": "bottom", "child": box}},
        {"grid": {"count": [3, 2], "step": [12, 12], "child": box}},
        {"circular": {"count": 5, "angle": 180, "child": {"translate": {"v": [20, 0, 0], "child": box}}}},
        {"difference": [box, {"hole": {"d": 2, "csink_d": 4}}, {"hole": {"d": 2, "cbore_d": 4, "cbore_depth": 2}}]},
    ]
    for tree in trees:
        c = build({"p": tree})
        assert "defineFeature" in c.source
        assert c.eval_script.startswith("function(context is Context")


def test_grid_counts_and_limits():
    c = build({"p": {"grid": {"count": [4, 3], "step": [10, 10], "child": {"box": {"size": [1, 1, 1]}}}}})
    assert c.source.count("transform(vector(") == 11  # 12 instances minus the original
    with pytest.raises(BuildError):
        build({"p": {"grid": {"count": [50, 50], "step": [1, 1], "child": {"box": {"size": [1, 1, 1]}}}}})
    with pytest.raises(BuildError):
        build({"p": {"grid": {"count": [2], "step": [0], "child": {"box": {"size": [1, 1, 1]}}}}})


def test_each_node_is_wrapped_for_error_mapping():
    c = build(CUBE)
    assert c.source.count("catch (e) { bpFail(") == len(c.op_paths) + 1  # + part naming
    assert 'bpFail("parts.cube/difference[0]/box", e)' in c.source


def test_new_node_type_is_one_function_plus_register():
    @compiler.register("dummy_cube", fields=["s"])
    def _dummy(c, n):
        s = c.num(n, "s", positive=True)
        i = c.new_op(n)
        c.emit(n, [f"fCuboid(context, {c.oid(i)}, {{ }}); // {s}"])
        return f"qCreatedBy({c.oid(i)}, EntityType.BODY)"

    try:
        c = build({"p": {"dummy_cube": {"s": 3}}})
        assert "parts.p/dummy_cube" in c.op_paths.values()
    finally:
        del compiler.NODE_TYPES["dummy_cube"]


def test_parse_node_error():
    assert parse_node_error("bp@parts.x/fillet@ FILLET_FAILED") == ("parts.x/fillet", "FILLET_FAILED")
    assert parse_node_error("something else") is None


def test_part_must_be_object_and_nonempty():
    with pytest.raises(BuildError):
        compile_parts("t", {}, {}, "2931")
    with pytest.raises(BuildError):
        compile_parts("", {}, {"p": {"box": {"size": [1, 1, 1]}}}, "2931")
