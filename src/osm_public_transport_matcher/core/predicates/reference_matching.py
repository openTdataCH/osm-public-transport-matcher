"""Reference matching through profile-approved, scoped identifier mappings.

Each commit names the branch that decided it, prefixed with the rule namespace:
``<namespace>_reference_one_osm`` (one OSM element carries the value),
``<namespace>_reference_one_source`` (one source stop carries a station value) and
``<namespace>_reference_local_ref`` (platform code equals ``local_ref``).
"""
from collections import defaultdict

from osm_public_transport_matcher.core.predicates import BasePredicate
from osm_public_transport_matcher.core.predicates.distance_matching import bipartite_match_max_cardinality
from osm_public_transport_matcher.core.predicates.identifier_matching import identified_stations
from osm_public_transport_matcher.core.utils.common import haversine_distance


class ReferencePredicate(BasePredicate):
    """Link stops through identifiers that a profile reference rule declares comparable."""

    def run(self, ctx):
        # Where an identifier already linked part of a station, its other elements
        # and stops are no longer the whole station: only platform codes may link
        # them here, not the station-level shortcuts.
        identified = identified_stations(ctx)
        for rule in ctx.profile.reference_rules:
            candidates_by_value = ctx.osm.get_all_unmatched_grouped(rule.osm_tag)
            groups = defaultdict(list)
            for stop in ctx.source.get_unmatched_records():
                for reference in stop.references:
                    if reference.namespace == rule.namespace and reference.scope == rule.scope and (
                        rule.source_namespace is None or stop.namespace == rule.source_namespace
                    ):
                        groups[(stop.namespace, reference.value)].append((stop, reference))
            for (_, value), entries in sorted(groups.items()):
                entries = [(stop, reference) for stop, reference in entries if stop.key not in ctx.source.matched_ids]
                if not entries:
                    continue
                candidates = candidates_by_value.get(value, [])
                candidates = [node for node in candidates if not ctx.osm.is_used(node.node_id)
                              and rule.accepts(entries[0][0], entries[0][1], node)]
                if not candidates:
                    continue
                if rule.scope != 'station' and len(entries) > 1:
                    ctx.diagnostics.append({
                        'code': 'ambiguous_reference', 'stage': self.name,
                        'source_keys': sorted(stop.key for stop, _ in entries),
                        'reference_namespace': rule.namespace, 'reference_value': value,
                        'reason': 'Multiple source stops declare the same stop-scoped identifier.',
                    })
                    continue
                # A station reference can link several platforms to one OSM station anchor.
                if rule.scope == 'station' and len(candidates) == 1 and value not in identified:
                    candidate = candidates[0]
                    for stop, _ in sorted(entries, key=lambda item: item[0].key):
                        self._commit(ctx, stop, candidate, rule, value, 'one_osm',
                                     'One OSM element carries the station reference',
                                     lock_osm=False)
                    ctx.lock_osm_entry(candidate)
                elif rule.scope == 'station' and len(entries) == 1 and value not in identified:
                    stop = entries[0][0]
                    for osm in sorted(candidates, key=lambda node: str(node.node_id)):
                        self._commit(ctx, stop, osm, rule, value, 'one_source',
                                     'One source stop carries the station reference',
                                     lock_source=False)
                    ctx.lock_source_entry(stop)
                elif rule.scope != 'station':
                    stop = entries[0][0]
                    if len(candidates) == 1:
                        self._commit(ctx, stop, candidates[0], rule, value, 'one_osm',
                                     'One OSM element carries the reference')
                    else:
                        code = (stop.platform_code or '').strip().lower()
                        compatible = [
                            osm for osm in candidates
                            if code and (osm.local_ref or '').strip().lower() == code
                        ]
                        if len(compatible) == 1:
                            self._commit(ctx, stop, compatible[0], rule, value, 'local_ref',
                                         'Reference and platform code equal to local_ref')
                else:
                    stops_by_code = defaultdict(list)
                    for stop, _ in entries:
                        code = (stop.platform_code or '').strip().lower()
                        if code:
                            stops_by_code[code].append(stop)
                    osm_by_code = defaultdict(list)
                    for osm in candidates:
                        code = (osm.local_ref or '').strip().lower()
                        if code:
                            osm_by_code[code].append(osm)
                    for code in sorted(stops_by_code):
                        bucket_stops = stops_by_code[code]
                        bucket_osm = osm_by_code.get(code, [])
                        if not bucket_osm:
                            continue
                        for ai, oi, _ in bipartite_match_max_cardinality(bucket_stops, bucket_osm, max_distance=None):
                            self._commit(ctx, bucket_stops[ai], bucket_osm[oi], rule, value, 'local_ref',
                                         'Reference and platform code equal to local_ref')

    @staticmethod
    def _commit(ctx, stop, osm, rule, value, branch, notes, *, lock_source=True, lock_osm=True):
        before = len(ctx.all_matches)
        ctx.commit(source_node=stop, osm_node=osm, match_type=f'{rule.namespace}_reference_{branch}',
                   distance_m=haversine_distance(stop.lat, stop.lon, osm.lat, osm.lon), notes=notes,
                   lock_source=lock_source, lock_osm=lock_osm)
        ctx.all_matches[before].evidence.update({
            'reference': {'namespace': rule.namespace, 'value': value, 'scope': rule.scope},
            'osm_tag': rule.osm_tag,
            'source_namespace': stop.namespace,
        })
