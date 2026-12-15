"""Shared axis-query construction for revolve and circular pattern.

A Part Studio has no world-axis entities, so an axis cannot be named the way
a datum plane can. What a feature's axis parameter does accept is a line
edge, which these helpers reference one of two ways:

- `axis_edge_id`: the deterministic id of an existing linear edge (a body
  edge from `list_entities`, or a sketch line).
- `axis_feature_id`: the feature id of a sketch holding a line along the
  axis; every edge that sketch created is the axis.

`qCreatedBy(makeId("Top"), EntityType.EDGE)`, which the builders used before,
resolves to the four boundary edges of the datum plane and the feature fails
with `REVOLVE_SELECT_AXIS` / `REGEN_ERROR`.
"""

from typing import Any, Dict, Optional


def build_axis_query(
    parameter_id: str,
    axis_edge_id: Optional[str] = None,
    axis_feature_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a query-list parameter that selects a single line as an axis.

    Args:
        parameter_id: Feature parameter id ("axis" for both revolve and
            circularPattern).
        axis_edge_id: Deterministic id of a linear edge. Wins over
            `axis_feature_id` when both are given.
        axis_feature_id: Feature id of a sketch holding the axis line.

    Raises:
        ValueError: If neither reference is given.
    """
    if axis_edge_id:
        query: Dict[str, Any] = {
            "btType": "BTMIndividualQuery-138",
            "deterministicIds": [axis_edge_id],
            "queryStatement": None,
            "queryString": "",
        }
    elif axis_feature_id:
        query = {
            "btType": "BTMIndividualQuery-138",
            "deterministicIds": [],
            "queryStatement": None,
            "queryString": (
                f'query = qCreatedBy(makeId("{axis_feature_id}"), EntityType.EDGE);'
            ),
        }
    else:
        raise ValueError(
            "An axis needs a line to reference: pass axis_edge_id (a linear "
            "edge or sketch line id) or axis_feature_id (a sketch holding the "
            "axis line). A world axis name alone selects nothing."
        )
    return {
        "btType": "BTMParameterQueryList-148",
        "queries": [query],
        "parameterId": parameter_id,
        "parameterName": "",
    }
