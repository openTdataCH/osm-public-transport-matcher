"""Duplicates problem predicate — flags redundant source or OSM entries."""

from __future__ import annotations

from osm_public_transport_matcher.core.problem_detection.result import ProblemResult
from osm_public_transport_matcher.core.problem_detection.context import ProblemContext


from osm_public_transport_matcher.core.models import MatchRecord, SourceStop, OsmNode

OSM_DUPLICATE = ProblemResult(problem_type='duplicates', priority=3, has_osm_duplicate=True)
SOURCE_DUPLICATE = ProblemResult(problem_type='duplicates', priority=2, has_source_duplicate=True)
BOTH_DUPLICATE = ProblemResult(problem_type='duplicates', priority=2, has_source_duplicate=True, has_osm_duplicate=True)


def duplicates_problem(ctx: ProblemContext, record: MatchRecord | SourceStop | OsmNode) -> list[ProblemResult]:
    """The duplicate that ``record`` reports, if any.

    A duplicate is a fact about one stop. An unmatched stop reports its own; a
    matched stop is reported by one of its matches, chosen by the context.
    When the same match reports both a source duplicate and an OSM duplicate,
    one P2 problem carries both flags.
    """
    if isinstance(record, MatchRecord):
        is_osm = ctx.duplicate_report_by_osm.get(str(record.osm_node.node_id)) is record
        is_source = ctx.duplicate_report_by_source.get(str(record.source_node.key)) is record
        if is_osm and is_source:
            return [BOTH_DUPLICATE]
        if is_osm:
            return [OSM_DUPLICATE]
        if is_source:
            return [SOURCE_DUPLICATE]
    elif isinstance(record, SourceStop):
        if str(record.key) in ctx.duplicate_key_map:
            return [SOURCE_DUPLICATE]
    elif str(record.node_id) in ctx.duplicate_osm_node_ids:
        return [OSM_DUPLICATE]
    return []
