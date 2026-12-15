"""Enclosure expansion: parts, validation and node paths (no network)."""

import copy

import pytest

from onshape_mcp.csg import BuildError, compile_parts

CASE = {
    "inner": [50, 30, 20],
    "wall": 2,
    "floor": 2,
    "r": 3,
    "split": {"lid_h": 8, "lip_h": 2, "clearance": 0.2},
    "layout": "print",
    "standoffs": [
        {"at": [-15, 0], "h": 5, "od": 6, "hole_d": 2.5},
        {"at": [15, 0], "h": 5, "od": 6, "hole_d": 2.5},
    ],
    "cutouts": [
        {"face": "+X", "shape": "rounded_rect", "size": [9, 3.5], "r": 1.2, "pos": 0, "z": 6}
    ],
}


def build(enc, key="case"):
    return compile_parts("t", None, {key: {"enclosure": enc}}, "2931")


def broken(**changes):
    enc = copy.deepcopy(CASE)
    for k, v in changes.items():
        enc[k] = v
    return enc


def test_makes_base_and_lid_parts():
    c = build(CASE)
    assert c.part_names == ["case_base", "case_lid"]
    assert '"case_base"' in c.source and '"case_lid"' in c.source


def test_no_split_makes_open_base_only():
    enc = broken()
    del enc["split"]
    assert build(enc).part_names == ["case_base"]


def test_outer_matches_inner():
    a = build(CASE)
    enc = broken()
    del enc["inner"]
    enc["outer"] = [54, 34, 24]
    b = build(enc)
    assert a.source.replace(" ", "") == b.source.replace(" ", "")


def test_params_in_enclosure_fields():
    enc = broken(wall="w")
    c = compile_parts("t", {"w": 2}, {"case": {"enclosure": enc}}, "2931")
    assert c.part_names == ["case_base", "case_lid"]


def test_cutout_errors_map_to_cutout_path():
    c = build(CASE)
    paths = set(c.op_paths.values())
    assert "parts.case/enclosure/cutouts[0]" in paths
    assert "parts.case/enclosure/standoffs[0]" in paths
    assert "parts.case/enclosure/standoffs[1]/hole" in paths
    assert "parts.case/enclosure/layout" in paths


def test_cutout_only_cuts_the_part_it_touches():
    c = build(CASE)
    cut = [p for p in c.op_paths.values() if p == "parts.case/enclosure/cutouts[0]"]
    assert len(cut) == 1  # the base only: z 4.25..7.75 is below the lid


def test_cutout_in_lid_zone_cuts_lid():
    enc = broken(cutouts=[{"face": "+Y", "shape": "circle", "d": 4, "z": 20}])
    c = build(enc)
    assert sum(p == "parts.case/enclosure/cutouts[0]" for p in c.op_paths.values()) == 1
    assert any(
        p.startswith("parts.case/enclosure/lid") or p == "parts.case/enclosure/layout"
        for p in c.op_paths.values()
    )


def test_top_cutout_needs_split():
    enc = broken(cutouts=[{"face": "top", "shape": "circle", "d": 4, "pos": [5, 0]}])
    assert build(enc).part_names == ["case_base", "case_lid"]
    del enc["split"]
    with pytest.raises(BuildError) as exc:
        build(enc)
    assert exc.value.path == "parts.case/enclosure/cutouts[0]"


def test_extra_nodes_union_and_subtract():
    enc = broken(
        extra={
            "base": [{"translate": {"v": [0, 0, 0], "child": {"box": {"size": [2, 2, 2]}}}}],
            "lid_subtract": [{"cylinder": {"h": 30, "d": 3}}],
        }
    )
    c = build(enc)
    paths = set(c.op_paths.values())
    assert "parts.case/enclosure/extra.base[0]/translate" in paths
    assert "parts.case/enclosure/extra.lid_subtract[0]/cylinder" in paths


@pytest.mark.parametrize(
    "enc,where",
    [
        (broken(cutouts=[{"face": "left", "size": [1, 1], "z": 5}]), "cutouts[0]"),
        (broken(cutouts=[{"face": "+X", "size": [1, 1], "z": 5, "x": 1}]), "cutouts[0]"),
        (broken(cutouts=[{"face": "+X", "size": [1, 1], "z": 50}]), "cutouts[0]"),
        (broken(cutouts=[{"face": "+X", "size": [1, 1], "z": 5, "pos": 20}]), "cutouts[0]"),
        (broken(cutouts=[{"face": "+X", "shape": "star", "size": [1, 1], "z": 5}]), "cutouts[0]"),
        (broken(split={"lid_h": 24, "lip_h": 2}), "split"),
        (broken(split={"lid_h": 30}), "split"),
        (broken(split={"lid_h": 2}), "split"),
        (broken(split={"lid_h": 8, "lip_h": 2, "clearance": 2}), "split"),
        (broken(split={"lid_h": 8, "lip_h": 7}), "split"),
        (broken(standoffs=[{"at": [24, 0], "h": 5, "od": 6}]), "standoffs[0]"),
        (broken(standoffs=[{"at": [0, 0], "h": 25, "od": 6}]), "standoffs[0]"),
        (broken(standoffs=[{"at": [0, 0], "h": 5, "od": 6, "hole_d": 6}]), "standoffs[0]"),
        (broken(r=20), "enclosure"),
        (broken(layout="flat"), "enclosure"),
        (broken(bogus=1), "enclosure"),
        (broken(outer=[54, 34, 24]), "enclosure"),
    ],
)
def test_validation_errors(enc, where):
    with pytest.raises(BuildError) as exc:
        build(enc)
    assert exc.value.path.startswith("parts.case/enclosure")
    assert where in exc.value.path


def test_part_name_collision():
    with pytest.raises(BuildError):
        compile_parts(
            "t",
            None,
            {"case": {"enclosure": CASE}, "case_lid": {"box": {"size": [1, 1, 1]}}},
            "2931",
        )


def test_enclosure_only_at_top_level():
    with pytest.raises(BuildError) as exc:
        compile_parts(
            "t", None, {"p": {"union": [{"enclosure": CASE}, {"box": {"size": [1, 1, 1]}}]}}, "2931"
        )
    assert "top level" in exc.value.message
