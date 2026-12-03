"""Route contradiction predicate for matched source↔OSM stop pairs."""

from __future__ import annotations

from osm_public_transport_matcher.core.models import MatchRecord, SourceStop, OsmNode
from osm_public_transport_matcher.core.problem_detection.context import ProblemContext
from osm_public_transport_matcher.core.problem_detection.result import ProblemResult
from osm_public_transport_matcher.core.utils.route_matching import classify_route_alignment


def contradicts_route_matching_problem(
    ctx: ProblemContext,
    record: MatchRecord | SourceStop | OsmNode,
) -> list[ProblemResult]:
    if not isinstance(record, MatchRecord):
        return []
    if record.match_type == 'source_duplicate_propagation':
        return []

    source_route_evidence = ctx.get_covered_route_evidence(str(record.source_node.key))
    osm_node_routes = ctx.osm_node_routes.get(str(record.osm_node.node_id), [])
    osm_direction_names = ctx.osm_name_dirs.get(str(record.osm_node.node_id), set())

    alignment = classify_route_alignment(
        source_route_evidence,
        osm_node_routes,
        osm_direction_names,
        route_state=ctx.route_state,
    )
    if alignment in {'token_contradiction', 'direction_contradiction'}:
        return [ProblemResult(problem_type='contradicts_route_matching', priority=2)]
    return []