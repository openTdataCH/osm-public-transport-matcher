"""Identifier matching: OSM elements that name their exact source stop.

Swiss mappers tag platforms and stop positions with ``ref:sloid``, the ATLAS
identifier of one platform. Such a value decides on its own: no distance, name
or route evidence is needed, and every element that carries it is linked, for
example a platform and its stop position. The rule runs first, so the later
rules never give a tagged element to another stop.

A value names a stop only within the profile's ``long_distance``: a farther one
was usually copied from another stop. That element is left to the other rules
and its identifier is reported, like values that name no source stop or are
malformed.
"""
from osm_public_transport_matcher.core.identifiers import IdentifierIndex
from osm_public_transport_matcher.core.predicates import BasePredicate

NOTES = 'The OSM element carries the identifier of the source stop'


class IdentifierPredicate(BasePredicate):
    """Link every OSM element to the source stops its identifier tags name."""

    def run(self, ctx):
        stops = ctx.source.get_all_rows_as_dict().values()
        for rule in ctx.profile.identifier_rules:
            index = IdentifierIndex(rule, stops)
            match_type = f'{rule.namespace}_identifier'
            # Stations are anchors and never matched; two-sided stop middles are
            # shared stop_positions whose match status comes from their two sides.
            readings = []
            readings_by_node = {}
            for node in ctx.osm.get_unmatched_nodes():
                if node.is_station or ctx.osm.is_two_sided_middle(node.node_id):
                    continue
                reading = index.read(node, ctx.profile.long_distance)
                if reading and reading.stops:
                    readings.append((node, reading))
                    readings_by_node[node.node_id] = reading

            # Two sides of a two-sided stop belong to two distinct source stops;
            # when both sides name the exact same single stop (copy-paste error),
            # skip both so TwoSidedStopPredicate assigns them to both platforms.
            conflicting_sides = set()
            for _, side_1_id, side_2_id in ctx.osm.get_two_sided_stops():
                reading_1 = readings_by_node.get(side_1_id)
                reading_2 = readings_by_node.get(side_2_id)
                if reading_1 is None or reading_2 is None:
                    continue
                keys_1 = {stop.key for stop, _, _ in reading_1.stops}
                keys_2 = {stop.key for stop, _, _ in reading_2.stops}
                if len(keys_1 | keys_2) == 1:
                    conflicting_sides.update((side_1_id, side_2_id))

            for node, reading in readings:
                if node.node_id in conflicting_sides:
                    continue
                for stop, value, distance in reading.stops:
                    ctx.commit(stop, node, match_type, distance, NOTES,
                               evidence={'identifier': {'namespace': rule.namespace, 'value': value}})


def identified_stations(ctx):
    """Station references of the stops and elements that an identifier already linked.

    At such a station the free elements and stops are no longer the whole
    station, so the shortcuts of later rules that assume they are, one OSM
    element or one source stop for a station or a name, must not apply there.
    """
    stations = set()
    for record in ctx.all_matches:
        if 'identifier' in record.evidence:
            stations.update((record.source_node.station_ref, record.osm_node.station_ref))
    stations.discard(None)
    stations.discard('')
    return stations
