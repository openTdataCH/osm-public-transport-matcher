"""
Two-sided stop matching.

A PTv2 two-sided stop is one ``public_transport=stop_position`` with an element on
each side, all three carrying the same station reference. For each one, match the
two sides to the two unmatched source stops with that reference, choosing the
assignment with the smaller total distance. On a tie, the stop with the smaller
key takes the side with the smaller node id. The middle stop_position stays
unmatched and counts as matched once both sides are.

The rule runs before reference matching: that rule sees the grouped stop as one
element and would link both source stops to its representative.
"""
from __future__ import annotations

from osm_public_transport_matcher.core.pipeline import MatchingContext
from osm_public_transport_matcher.core.predicates import BasePredicate
from osm_public_transport_matcher.core.utils.common import haversine_distance


class TwoSidedStopPredicate(BasePredicate):
    """Assign two source stops to the two sides of each two-sided stop with their station reference."""

    def run(self, ctx: MatchingContext) -> None:
        two_sided_reps = ctx.osm.get_two_sided_stop_representatives()
        if not two_sided_reps:
            return
        match_type = f'{ctx.profile.station_reference_namespace}_two_sided_stop'

        unmatched_source = ctx.source.get_unmatched_records()
        source_by_uic: dict[str, list] = {}
        for entry in unmatched_source:
            if not ctx.profile.allows_station_reference(entry):
                continue
            uic = (entry.station_ref or "").strip()
            if not uic:
                continue
            source_by_uic.setdefault(uic, []).append(entry)

        for rep_id in two_sided_reps:
            stop = ctx.osm.get_two_sided_stop_for_representative(rep_id)
            if stop is None:
                continue

            middle_node_id, side_node_id_1, side_node_id_2 = stop
            if ctx.osm.is_used(middle_node_id):
                continue

            side_nodes = []
            for node_id in (side_node_id_1, side_node_id_2):
                node_entity = ctx.osm.get_by_node_id(node_id)
                if node_entity is None:
                    continue
                node = getattr(node_entity, 'representative', node_entity)
                if node.node_id == middle_node_id:
                    continue
                if ctx.osm.is_used(node.node_id):
                    continue
                side_nodes.append(node)

            if len(side_nodes) not in (1, 2):
                continue

            uic = (side_nodes[0].station_ref or "").strip()
            if not uic:
                continue

            # Sorted by key, so that when both assignments are equally long (both
            # stops at one coordinate) the input order does not choose the sides:
            # the stop with the smaller key takes the side with the smaller node id.
            candidates = sorted((entry for entry in source_by_uic.get(uic, []) if entry.key not in ctx.source.matched_ids),
                                key=lambda entry: entry.key)
            if len(side_nodes) == 1:
                if len(candidates) != 1:
                    continue
                source_entry, side_node = candidates[0], side_nodes[0]
                dist = haversine_distance(source_entry.lat, source_entry.lon, side_node.lat, side_node.lon)
                if dist is None:
                    continue
                chosen_pairs = ((source_entry, side_node, dist),)
            else:
                if len(candidates) != 2:
                    continue

                source_a, source_b = candidates[0], candidates[1]
                side_a, side_b = side_nodes[0], side_nodes[1]

                d_aa = haversine_distance(source_a.lat, source_a.lon, side_a.lat, side_a.lon)
                d_ab = haversine_distance(source_a.lat, source_a.lon, side_b.lat, side_b.lon)
                d_ba = haversine_distance(source_b.lat, source_b.lon, side_a.lat, side_a.lon)
                d_bb = haversine_distance(source_b.lat, source_b.lon, side_b.lat, side_b.lon)

                if None in (d_aa, d_ab, d_ba, d_bb):
                    continue

                # Evaluate both 2x2 assignments and pick the smaller total distance.
                direct_total = d_aa + d_bb
                cross_total = d_ab + d_ba
                if direct_total <= cross_total:
                    chosen_pairs = ((source_a, side_a, d_aa), (source_b, side_b, d_bb))
                else:
                    chosen_pairs = ((source_a, side_b, d_ab), (source_b, side_a, d_ba))

            for source_entry, side_node, dist in chosen_pairs:
                if source_entry.key in ctx.source.matched_ids:
                    continue
                if ctx.osm.is_used(side_node.node_id):
                    continue
                if side_node.node_id == middle_node_id:
                    continue

                ctx.commit(
                    source_node=source_entry,
                    osm_node=side_node,
                    match_type=match_type,
                    distance_m=dist,
                    notes=f"Two-sided stop side matched (middle node {middle_node_id})",
                )
