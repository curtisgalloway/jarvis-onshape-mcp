"""Create (or reuse) a sketch line along a world axis for axis parameters."""

from typing import Any, Dict

from ..builders.sketch import SketchBuilder, SketchPlane
from .feature_apply import apply_feature_and_check

# Helper sketches are drawn this long (mm); only the direction matters.
AXIS_LINE_MM = 10.0

# (sketch plane, line end point in plane coordinates). Front is XZ, Top is XY.
_AXIS_LINES = {
    "X": ("Top", (AXIS_LINE_MM, 0.0)),
    "Y": ("Top", (0.0, AXIS_LINE_MM)),
    "Z": ("Front", (0.0, AXIS_LINE_MM)),
}


def axis_sketch_name(axis: str) -> str:
    """Name of the helper sketch for a world axis."""
    return f"Axis {axis} (reference)"


async def ensure_axis_sketch(
    client: Any,
    partstudio_manager: Any,
    document_id: str,
    workspace_id: str,
    element_id: str,
    axis: str,
) -> str:
    """Return the feature id of a sketch holding a line on world axis `axis`.

    Reuses an existing helper sketch of the same name, so repeated revolves
    and patterns about one axis do not pile up sketches.

    Raises:
        ValueError: If `axis` is not X, Y or Z, or the sketch fails to build.
    """
    axis = str(axis).upper()
    if axis not in _AXIS_LINES:
        raise ValueError(f"axis must be X, Y or Z, got {axis!r}")
    name = axis_sketch_name(axis)

    features_doc: Dict[str, Any] = await partstudio_manager.get_features(
        document_id, workspace_id, element_id
    )
    for feature in features_doc.get("features") or []:
        if feature.get("name") == name and feature.get("featureId"):
            return feature["featureId"]

    plane_name, end = _AXIS_LINES[axis]
    plane_id = await partstudio_manager.get_plane_id(
        document_id, workspace_id, element_id, plane_name
    )
    sketch = SketchBuilder(
        name=name, plane=SketchPlane[plane_name.upper()], plane_id=plane_id
    )
    sketch.add_line(start=(0.0, 0.0), end=end)
    result = await apply_feature_and_check(
        client, document_id, workspace_id, element_id, sketch.build()
    )
    if not result.ok:
        raise ValueError(
            f"Axis helper sketch failed: {result.status} {result.error_message}"
        )
    return result.feature_id
