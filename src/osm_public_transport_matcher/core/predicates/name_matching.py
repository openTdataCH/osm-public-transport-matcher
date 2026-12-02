"""
Name-based matching predicate.

Matches source ``name`` against OSM ``name`` / ``uic_name`` /
``gtfs:name``. A single candidate proposes ``name_one_osm``; among several,
a unique candidate whose ``local_ref`` equals the platform code proposes
``name_local_ref``. Only uncontested OSM elements (proposed by a single
source stop) are committed.
"""
from collections import defaultdict

from osm_public_transport_matcher.core.pipeline import MatchingContext
from osm_public_transport_matcher.core.predicates import BasePredicate
from osm_public_transport_matcher.core.predicates.identifier_matching import identified_stations
from osm_public_transport_matcher.core.utils.common import haversine_distance

class NamePredicate(BasePredicate):
    """Match source name against OSM name index."""

    def run(self, ctx: MatchingContext) -> None:
        # At a station where an identifier linked some elements, the one element
        # left with a name is not the stop by elimination: only local_ref decides.
        identified = identified_stations(ctx)
        proposals: dict[str, list[tuple]] = defaultdict(list)

        for entry in ctx.source.get_unmatched_records():
            name = (entry.name or '').strip()
            if not name:
                continue

            candidates = ctx.osm.get_by_name(name)
            if not candidates:
                continue

            osm = None
            match_type = 'name_one_osm'
            if len(candidates) == 1 and entry.station_ref not in identified:
                osm = candidates[0]
            else:
                match_type = 'name_local_ref'
                # Refine by platform_code == local_ref; refuse if several distinct elements share it.
                desig = (entry.platform_code or '').strip().lower()
                if desig:
                    matching = {
                        c.node_id: c for c in candidates
                        if (c.local_ref or '').strip().lower() == desig
                    }
                    if len(matching) == 1:
                        osm = next(iter(matching.values()))

            if osm:
                dist = haversine_distance(
                    entry.lat, entry.lon,
                    osm.lat, osm.lon
                )
                if ctx.profile.name_match_max_distance is not None and dist > ctx.profile.name_match_max_distance:
                    continue
                proposals[osm.node_id].append((entry, osm, match_type, dist, len(candidates), name))

        for osm_id in sorted(proposals):
            if len(proposals[osm_id]) != 1:
                continue
            entry, osm, match_type, dist, candidate_count, name = proposals[osm_id][0]
            ctx.commit(
                source_node=entry,
                osm_node=osm,
                match_type=match_type,
                distance_m=dist,
                notes=f"Name index match ({candidate_count} candidates)",
                evidence={'source_name': name, 'candidate_count': candidate_count, 'platform_code': entry.platform_code},
            )
