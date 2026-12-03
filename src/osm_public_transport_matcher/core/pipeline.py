"""
Pipeline framework for the matching process.

Defines MatchingContext (shared state), PipelineOutput, the sequential runner,
and the make_match() helper used by all predicates.
"""
from dataclasses import dataclass, field
from contextlib import nullcontext
from itertools import groupby
import logging
from typing import TYPE_CHECKING
from osm_public_transport_matcher.core.profile import MatchingProfile
from osm_public_transport_matcher.core.route_state import RouteState

from osm_public_transport_matcher.core.utils.common import haversine_distance
from osm_public_transport_matcher.core.models import MatchRecord, PipelineResult
from osm_public_transport_matcher.progress import progress_stage, validate_stage_order

if TYPE_CHECKING:
    from osm_public_transport_matcher.core.state import SourceState, OsmState
    from osm_public_transport_matcher.core.predicates import BasePredicate

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Core types
# ---------------------------------------------------------------------------

@dataclass
class MatchingContext:
    """Robust, shared context referencing state managers for the pipeline run."""

    # Encapsulated state managers
    source: 'SourceState'
    osm: 'OsmState'
    
    # Internal Tracking
    all_matches: list['MatchRecord'] = field(default_factory=list)
    diagnostics: list[dict] = field(default_factory=list)

    # Config
    max_distance: float = 50.0
    profile: MatchingProfile = field(default_factory=MatchingProfile)
    route_state: RouteState = field(default_factory=RouteState)

    def commit(self,
               source_node,
               osm_node,
               match_type: str,
               distance_m: float,
               notes: str,
               evidence: dict | None = None,
               *,
               lock_source: bool = True,
               lock_osm: bool = True) -> None:
        """
        Atomically records a direct match and locks the matched entities.

        Both OSM pair partners (``osm_pair_propagation``) and source duplicate
        followers (``source_duplicate_propagation``) are expanded once in
        ``run_pipeline()`` after all rules finish.

        Callers that intentionally commit the same OSM unit to multiple source stops
        (or the same source unit to multiple OSM elements) in one batch can pass
        ``lock_osm=False`` or ``lock_source=False``, then finalize locks with
        ``lock_osm_entry()`` / ``lock_source_entry()``.
        """
        source_node = getattr(source_node, 'representative', source_node)
        osm_node = getattr(osm_node, 'representative', osm_node)

        record = MatchRecord(
            source_node=source_node,
            osm_node=osm_node,
            match_type=match_type,
            distance_m=distance_m,
            notes=notes,
            evidence={'rule': match_type, 'distance_m': distance_m, **(evidence or {})},
        )
        self.all_matches.append(record)

        if lock_source:
            self.source.add_matched_key(source_node.key)
        if lock_osm and osm_node.node_id and osm_node.node_id != 'NA':
            self.osm.mark_used(osm_node.node_id)

    def lock_source_entry(self, source_entry) -> None:
        """Lock a source stop after a deferred batch commit."""
        source_node = getattr(source_entry, 'representative', source_entry)
        self.source.add_matched_key(source_node.key)

    def lock_osm_entry(self, osm_entry) -> None:
        """Lock an OSM element after a deferred batch commit."""
        osm_node = getattr(osm_entry, 'representative', osm_entry)
        if osm_node.node_id and osm_node.node_id != 'NA':
            self.osm.mark_used(osm_node.node_id)


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------

def _expand_osm_pairs(ctx: MatchingContext) -> None:
    """Ensure both members of every PTv2 OSM pair link to the exact same source stops."""
    matches_by_osm: dict[str, dict[str, object]] = {}
    for record in ctx.all_matches:
        matches_by_osm.setdefault(record.osm_node.node_id, {})[record.source_node.key] = record.source_node

    for first, second in ctx.osm.pair_units():
        first_stops = matches_by_osm.get(first.node_id, {})
        second_stops = matches_by_osm.get(second.node_id, {})
        if not first_stops and not second_stops:
            continue
        for source_osm, target_osm, source_stops, target_stops in (
            (first, second, first_stops, second_stops),
            (second, first, second_stops, first_stops),
        ):
            missing_keys = sorted(source_stops.keys() - target_stops.keys())
            if not missing_keys:
                continue
            for key in missing_keys:
                stop = source_stops[key]
                dist = haversine_distance(stop.lat, stop.lon, target_osm.lat, target_osm.lon)
                ctx.all_matches.append(MatchRecord(
                    source_node=stop,
                    osm_node=target_osm,
                    match_type='osm_pair_propagation',
                    distance_m=dist,
                    notes=f'OSM group partner of: {source_osm.node_id}',
                    evidence={'representative_osm_id': source_osm.node_id},
                ))
            ctx.osm.mark_used(target_osm.node_id)


def _expand_source_duplicate_groups(ctx: MatchingContext) -> None:
    """Give every unmatched member of a matched source duplicate group all of its leader's links."""
    matches_by_source: dict[str, list[MatchRecord]] = {}
    for record in ctx.all_matches:
        matches_by_source.setdefault(record.source_node.key, []).append(record)

    unique_groups = sorted({tuple(group) for group in ctx.source.duplicate_key_map.values()})
    for group in unique_groups:
        leader_key = next((key for key in group if key in matches_by_source), None)
        if leader_key is None:
            continue
        leader_osm_by_id = {
            record.osm_node.node_id: record.osm_node
            for record in matches_by_source[leader_key]
        }
        leader_osm_nodes = [leader_osm_by_id[node_id] for node_id in sorted(leader_osm_by_id)]
        for key in group:
            if key in matches_by_source:
                continue
            follower = ctx.source.get_by_key(key)
            for osm_node in leader_osm_nodes:
                dist = haversine_distance(follower.lat, follower.lon, osm_node.lat, osm_node.lon)
                ctx.all_matches.append(MatchRecord(
                    source_node=follower,
                    osm_node=osm_node,
                    match_type='source_duplicate_propagation',
                    distance_m=dist,
                    notes=f'Propagated from representative: {leader_key}',
                    evidence={'representative_source_key': leader_key},
                ))
            ctx.source.add_matched_key(key)


def run_pipeline(predicates: list['BasePredicate'], ctx: MatchingContext) -> 'PipelineResult':
    """
    Run *predicates* sequentially.
    """
    validate_stage_order(getattr(predicate, 'progress_stage_id', None) for predicate in predicates)
    for public_stage_id, grouped in groupby(
        predicates,
        key=lambda predicate: getattr(predicate, 'progress_stage_id', None),
    ):
        context = progress_stage(public_stage_id) if public_stage_id else nullcontext()
        with context:
            for predicate in grouped:
                unmatched = ctx.source.get_unmatched_records()

                logger.info(
                    f"  Running {predicate.name} "
                    f"({len(unmatched)} unmatched source entries)…"
                )

                matches_before = len(ctx.all_matches)

                # The predicate algorithm directly interacts with ctx.commit(...) now
                predicate.run(ctx)

                matches_after = len(ctx.all_matches)
                logger.info(f"    → {predicate.name}: {matches_after - matches_before} matches")

    _expand_osm_pairs(ctx)
    _expand_source_duplicate_groups(ctx)

    # ----- Build output -----
    with progress_stage('stop_matching.unmatched'):
        unmatched_source = ctx.source.get_unmatched_nodes()
        unmatched_osm = ctx.osm.get_unmatched_nodes()

    return PipelineResult(
        matched=ctx.all_matches,
        unmatched_source=unmatched_source,
        unmatched_osm=unmatched_osm,
    )
