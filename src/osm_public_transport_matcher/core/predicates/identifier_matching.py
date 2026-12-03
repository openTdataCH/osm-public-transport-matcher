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
            # Stations are anchors and never matched.
            readings = [(node, reading) for node in ctx.osm.get_unmatched_nodes() if not node.is_station
                        for reading in (index.read(node, ctx.profile.long_distance),) if reading and reading.stops]
            for node, reading in readings:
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
