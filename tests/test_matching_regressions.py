"""Unit tests for the current matching pipeline API."""

from __future__ import annotations

import itertools

import pytest

from osm_public_transport_matcher.core.models import SourceStop, Reference, MatchRecord, OsmNode
from osm_public_transport_matcher.core.pipeline import MatchingContext, run_pipeline
from osm_public_transport_matcher.core.predicates import BasePredicate
from osm_public_transport_matcher.core.predicates.distance_matching import (
    LocalRefDistancePredicate,
    NearestDistancePredicate,
    bipartite_match_max_cardinality,
    GroupDistancePredicate,
)
from osm_public_transport_matcher.core.predicates.reference_matching import ReferencePredicate
from osm_public_transport_matcher.core.predicates.name_matching import NamePredicate
from osm_public_transport_matcher.core.predicates.two_sided_stop_matching import TwoSidedStopPredicate
from osm_public_transport_matcher.core.predicates.gtfs_route_matching import GtfsRoutePredicate
from osm_public_transport_matcher.api import _predicates, match
from osm_public_transport_matcher.profiles import MatchingProfile, SWITZERLAND
DEFAULT_PIPELINE = _predicates(SWITZERLAND)
from osm_public_transport_matcher.core.problem_detection.context import ProblemContext
from osm_public_transport_matcher.core.problem_detection.stop_predicates import contradicts_route_matching_problem
from osm_public_transport_matcher.core.state import SourceState, OsmState
from osm_public_transport_matcher.core.utils.common import haversine_distance
from osm_public_transport_matcher.profiles.switzerland import normalize_route_id


def _source_stop(source_id, lat, lon, station_ref, platform_code, name, operator):
    return SourceStop('atlas', source_id, lat, lon, name=name, platform_code=platform_code,
                      station_ref=station_ref, operator=operator,
                      references=(Reference('uic', station_ref, 'station'),) if station_ref else ())


def _source_row(source_id, number, platform_code, name, lat, lon):
    return _source_stop(source_id, lat, lon, number, platform_code, name, 'TEST')


def _osm_entry(
    node_id: str,
    lat: float,
    lon: float,
    *,
    name: str | None = None,
    uic_ref: str | None = None,
    uic_name: str | None = None,
    local_ref: str | None = None,
    public_transport: str | None = 'stop_position',
    railway: str | None = None,
    aerialway: str | None = None,
) -> dict:
    tags: dict[str, str | None] = {}
    if public_transport is not None:
        tags['public_transport'] = public_transport
    if name is not None:
        tags['name'] = name
    if uic_name is not None:
        tags['uic_name'] = uic_name
    if uic_ref is not None:
        tags['uic_ref'] = uic_ref
    if railway is not None:
        tags['railway'] = railway
    if aerialway is not None:
        tags['aerialway'] = aerialway
    return {
        'node_id': node_id,
        'lat': lat,
        'lon': lon,
        'local_ref': local_ref,
        'tags': tags,
    }


def _build_ctx(
    atlas_rows: list[dict],
    osm_entries: list[dict],
    *,
    duplicate_sloid_map: dict[str, list[str]] | None = None,
    node_routes: dict[str, list[dict]] | None = None,
    atlas_route_evidence_by_sloid: dict[str, dict[str, list]] | None = None,
    name_dirs: dict[str, set[str]] | None = None,
) -> MatchingContext:
    source_state = SourceState(
        atlas_rows,
        duplicate_key_map={f'atlas:{key}': [f'atlas:{member}' for member in members] for key, members in (duplicate_sloid_map or {}).items()},
        route_evidence_by_key={f'atlas:{key}': value for key, value in (atlas_route_evidence_by_sloid or {}).items()},
    )
    nodes = [OsmNode(entry['node_id'], entry['lat'], entry['lon'], local_ref=entry.get('local_ref'), tags=entry['tags']) for entry in osm_entries]
    for entries in (node_routes or {}).values():
        for entry in entries:
            entry['route_id_normalized'] = normalize_route_id(entry.get('gtfs_route_id'))
    osm_state = OsmState.from_records(nodes, node_routes=node_routes, name_dirs=name_dirs)
    return MatchingContext(source=source_state, osm=osm_state, max_distance=50.0, profile=SWITZERLAND)


def _osm_routes(*routes):
    return [{'gtfs_route_id': f'{route}-j26', 'direction_id': direction} for route, direction in routes]


def _source_routes(*routes):
    return {'gtfs': [{'route_id': f'{route}-j26', 'route_id_normalized': f'{route}-jXX', 'direction_id': direction}
                     for route, direction in routes]}


class SingleCommitPredicate(BasePredicate):
    def __init__(self, match_type: str, atlas_index: int, osm_id: str):
        super().__init__(name=match_type)
        self.match_type = match_type
        self.atlas_index = atlas_index
        self.osm_id = osm_id

    def run(self, ctx: MatchingContext) -> None:
        unmatched = ctx.source.get_unmatched_records()
        atlas_entry = unmatched[self.atlas_index]
        osm_entry = next(
            ctx.osm._wrap_entity(node_dict)
            for node_dict in ctx.osm._all_nodes.values()
            if node_dict['node_id'] == self.osm_id
        )
        ctx.commit(atlas_entry, osm_entry, self.match_type, 0.0, 'test')


class TestUtils:
    def test_haversine_distance_same_point(self):
        assert haversine_distance(47.0, 8.0, 47.0, 8.0) == pytest.approx(0.0, abs=0.001)

    def test_normalize_route_id(self):
        assert normalize_route_id('route-j25') == 'route-jXX'
        assert normalize_route_id('route-j1-j2') == 'route-jXX-jXX'
        assert normalize_route_id('plain-route') == 'plain-route'

    def test_is_osm_station(self):
        assert OsmNode('n1', 47.0, 8.0, None, None, None, None, '', '', 'station', None, None, None, {}).is_station is True
        assert OsmNode('n2', 47.0, 8.0, None, None, None, None, '', '', 'stop_position', None, None, None, {}).is_station is False
        assert OsmNode('n3', 47.0, 8.0, None, None, None, None, '', '', None, None, None, 'station', {}).is_station is False


class TestDefaultPipeline:
    def test_default_pipeline_runs_full_nearest_distance_sequence(self):
        nearest_predicates = [
            predicate for predicate in DEFAULT_PIPELINE
            if isinstance(predicate, NearestDistancePredicate)
        ]

        assert [
            (predicate.mode, predicate.pass_label)
            for predicate in nearest_predicates
        ] == [
            ('single', 'first'),
            ('ratio', 'first'),
            ('single', 'second'),
        ]

    def test_default_pipeline_runs_route_matching_before_distance_block(self):
        predicate_names = [predicate.name for predicate in DEFAULT_PIPELINE]

        assert predicate_names.index('GtfsRoutePredicate') < predicate_names.index('GroupDistancePredicate')


class TestBipartiteMatch:
    def test_max_cardinality_allows_partial_matching(self):
        atlas = [
            _source_stop('a1', 47.0000, 8.0000, 'u1', '1', 'A', 'T'),
            _source_stop('a2', 47.0005, 8.0005, 'u1', '2', 'A', 'T'),
            _source_stop('a3', 47.0100, 8.0100, 'u1', '3', 'A', 'T'),
        ]
        osm = [
            OsmNode('o1', 47.0001, 8.0001, None, 'A', None, 'u1', '', '', 'stop_position', None, None, None, {}),
            OsmNode('o2', 47.0006, 8.0006, None, 'A', None, 'u1', '', '', 'stop_position', None, None, None, {}),
        ]

        pairs = bipartite_match_max_cardinality(atlas, osm, max_distance=100)
        assert len(pairs) == 2

    def test_group_distance_tie_returns_the_same_assignment_in_any_input_order(self):
        # Both stops share one coordinate, so (s1->n1, s2->n2) and (s1->n2, s2->n1)
        # have the exact same total distance. Input order used to decide the winner.
        stops = [
            _source_row('s1', '8500001', '', 'Tie Stop', 47.0, 8.0),
            _source_row('s2', '8500001', '', 'Tie Stop', 47.0, 8.0),
        ]
        nodes = [
            OsmNode('n1', 47.0001, 8.0, name='Tie Stop', uic_ref='8500001', public_transport='platform'),
            OsmNode('n2', 46.9998, 8.0, name='Tie Stop', uic_ref='8500001', public_transport='platform'),
        ]

        expected_bipartite = {
            (stops[ai].key, nodes[oi].node_id)
            for ai, oi, _ in bipartite_match_max_cardinality(stops, nodes, max_distance=50.0)
        }
        assert len(expected_bipartite) == 2

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                src_list, node_list = list(source_order), list(node_order)
                bipartite = {
                    (src_list[ai].key, node_list[oi].node_id)
                    for ai, oi, _ in bipartite_match_max_cardinality(src_list, node_list, max_distance=50.0)
                }
                assert bipartite == expected_bipartite

                for profile, match_type in ((SWITZERLAND, 'uic_ref_group_distance'), (None, 'name_group_distance')):
                    output = match(src_list, node_list, profile) if profile else match(src_list, node_list)
                    got = {(r.source_node.key, r.osm_node.node_id) for r in output.matched if r.match_type == match_type}
                    assert got == expected_bipartite


class TestPipelineRunner:
    def test_empty_predicates_returns_all_unmatched(self):
        ctx = _build_ctx(
            [_source_row('s1', 'u1', '1', 'Stop 1', 47.0, 8.0)],
            [_osm_entry('o1', 47.0, 8.0, uic_ref='u1', name='Stop 1')],
        )

        output = run_pipeline([], ctx)

        assert output.matched == []
        assert [node.source_id for node in output.unmatched_source] == ['s1']

    def test_multiple_predicates_chain(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u1', '1', 'Stop 1', 47.0, 8.0),
                _source_row('s2', 'u2', '2', 'Stop 2', 47.1, 8.1),
            ],
            [
                _osm_entry('o1', 47.0, 8.0, uic_ref='u1', name='Stop 1'),
                _osm_entry('o2', 47.1, 8.1, uic_ref='u2', name='Stop 2'),
            ],
        )

        output = run_pipeline(
            [
                SingleCommitPredicate('pred_a', 0, 'o1'),
                SingleCommitPredicate('pred_b', 0, 'o2'),
            ],
            ctx,
        )

        assert [record.match_type for record in output.matched] == ['pred_a', 'pred_b']
        assert len(output.unmatched_source) == 0


class TestCurrentPredicates:
    def test_uic_reference_predicate_one_osm_candidate(self):
        ctx = _build_ctx(
            [_source_row('s1', '8503000', '1', 'Zürich HB', 47.3769, 8.5417)],
            [_osm_entry('osm_1', 47.3770, 8.5418, uic_ref='8503000', name='Zürich HB')],
        )

        ReferencePredicate().run(ctx)

        assert [(record.source_node.source_id, record.osm_node.node_id, record.match_type) for record in ctx.all_matches] == [
            ('s1', 'osm_1', 'uic_reference_one_osm')
        ]
        expected_dist = haversine_distance(47.3769, 8.5417, 47.3770, 8.5418)
        assert ctx.all_matches[0].distance_m == pytest.approx(expected_dist, abs=0.001)

    def test_name_match_predicate_refines_by_local_ref(self):
        ctx = _build_ctx(
            [_source_row('s1', '8503000', '2', 'Zürich HB', 47.3769, 8.5417)],
            [
                _osm_entry('osm_a', 47.3770, 8.5418, name='Zürich HB', local_ref='1'),
                _osm_entry('osm_b', 47.3771, 8.5419, name='Zürich HB', local_ref='2'),
            ],
        )

        NamePredicate().run(ctx)

        assert len(ctx.all_matches) == 1
        assert ctx.all_matches[0].osm_node.node_id == 'osm_b'
        assert ctx.all_matches[0].match_type == 'name_local_ref'

    def test_route_match_predicate_matches_by_gtfs_tokens(self):
        ctx = _build_ctx(
            [_source_row('s1', '8503000', '1', 'Zürich HB', 47.3769, 8.5417)],
            [_osm_entry('osm_1', 47.3770, 8.5418, uic_ref='8503000', name='Zürich HB')],
            node_routes={
                'osm_1': [
                    {'gtfs_route_id': '91-9-I-j26-1', 'direction_id': '0', 'route_name': 'Tram 9'},
                ],
            },
        )
        ctx.source._route_evidence_by_key = {
            'atlas:s1': {
                'gtfs': [
                    {
                        'route_id_normalized': '91-9-I-jXX-1',
                        'direction_id': '0',
                        'direction_name': 'Heuried -> Hirzenbach',
                    },
                ],
            }
        }

        GtfsRoutePredicate().run(ctx)

        assert len(ctx.all_matches) == 1
        assert ctx.all_matches[0].osm_node.node_id == 'osm_1'
        assert ctx.all_matches[0].match_type == 'gtfs_shared_route'

    def test_route_match_predicate_prefers_stronger_token_overlap(self):
        ctx = _build_ctx(
            [
                _source_row('s_weak', 'u1', '1', 'Stop', 47.00000, 8.00000),
                _source_row('s_strong', 'u1', '2', 'Stop', 47.00002, 8.00002),
            ],
            [_osm_entry('osm_1', 47.000021, 8.000021, uic_ref='u1', name='Stop')],
            node_routes={
                'osm_1': [
                    {'gtfs_route_id': 'route_a-j26', 'direction_id': '1', 'route_name': 'A'},
                    {'gtfs_route_id': 'route_b-j26', 'direction_id': '1', 'route_name': 'B'},
                    {'gtfs_route_id': 'route_c-j26', 'direction_id': '1', 'route_name': 'C'},
                ],
            },
            atlas_route_evidence_by_sloid={
                's_weak': {
                    'gtfs': [
                        {'route_id': 'route_a-j26', 'route_id_normalized': 'route_a-jXX', 'direction_id': '1'},
                        {'route_id': 'route_b-j26', 'route_id_normalized': 'route_b-jXX', 'direction_id': '1'},
                    ],
                },
                's_strong': {
                    'gtfs': [
                        {'route_id': 'route_a-j26', 'route_id_normalized': 'route_a-jXX', 'direction_id': '1'},
                        {'route_id': 'route_b-j26', 'route_id_normalized': 'route_b-jXX', 'direction_id': '1'},
                        {'route_id': 'route_c-j26', 'route_id_normalized': 'route_c-jXX', 'direction_id': '1'},
                    ],
                },
            },
        )

        GtfsRoutePredicate().run(ctx)

        assert len(ctx.all_matches) == 1
        assert ctx.all_matches[0].source_node.source_id == 's_strong'
        assert ctx.all_matches[0].osm_node.node_id == 'osm_1'
        assert ctx.all_matches[0].match_type == 'gtfs_shared_route'

    def test_route_match_predicate_skips_ambiguous_equal_token_matches(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u1', '1', 'Stop', 47.00000, 8.00000),
                _source_row('s2', 'u1', '2', 'Stop', 47.00001, 8.00001),
            ],
            [_osm_entry('osm_1', 47.000011, 8.000011, uic_ref='u1', name='Stop')],
            node_routes={
                'osm_1': [
                    {'gtfs_route_id': 'route_a-j26', 'direction_id': '1', 'route_name': 'A'},
                    {'gtfs_route_id': 'route_b-j26', 'direction_id': '1', 'route_name': 'B'},
                ],
            },
            atlas_route_evidence_by_sloid={
                's1': {
                    'gtfs': [
                        {'route_id': 'route_a-j26', 'route_id_normalized': 'route_a-jXX', 'direction_id': '1'},
                        {'route_id': 'route_b-j26', 'route_id_normalized': 'route_b-jXX', 'direction_id': '1'},
                    ],
                },
                's2': {
                    'gtfs': [
                        {'route_id': 'route_a-j26', 'route_id_normalized': 'route_a-jXX', 'direction_id': '1'},
                        {'route_id': 'route_b-j26', 'route_id_normalized': 'route_b-jXX', 'direction_id': '1'},
                    ],
                },
            },
        )

        GtfsRoutePredicate().run(ctx)

        assert ctx.all_matches == []

    def test_route_matching_before_distance_avoids_direction_conflict(self):
        atlas_rows = [
            _source_row('s_bad', '', '', '', 46.5221688, 6.5661288),
            _source_row('s_good', '', '', '', 46.5222554, 6.5656973),
        ]
        osm_entries = [
            _osm_entry('osm_1', 46.5222435, 6.5661495, public_transport='stop_position'),
        ]
        atlas_route_evidence_by_sloid = {
            's_bad': {
                'gtfs': [
                    {
                        'route_id': '91-m1-j26-1',
                        'route_id_normalized': '91-m1-jXX-1',
                        'direction_id': '0',
                    },
                ],
            },
            's_good': {
                'gtfs': [
                    {
                        'route_id': '91-m1-j26-1',
                        'route_id_normalized': '91-m1-jXX-1',
                        'direction_id': '1',
                    },
                ],
            },
        }
        node_routes = {
            'osm_1': [
                {
                    'relation_id': '79742',
                    'gtfs_route_id': '91-m1-j24-1',
                    'direction_id': '1',
                },
            ],
        }

        ctx = _build_ctx(
            atlas_rows,
            osm_entries,
            atlas_route_evidence_by_sloid=atlas_route_evidence_by_sloid,
            node_routes=node_routes,
        )
        run_pipeline(
            [
                GtfsRoutePredicate(),
                NearestDistancePredicate(mode='single', pass_label='first'),
            ],
            ctx,
        )

        assert [(record.source_node.source_id, record.osm_node.node_id) for record in ctx.all_matches] == [
            ('s_good', 'osm_1')
        ]

    def test_contradicts_route_matching_problem_flags_direction_conflict(self):
        ctx = ProblemContext(
            source_route_evidence_by_key={
                'atlas:s_bad': {
                    'gtfs': [
                        {
                            'route_id': '91-m1-j26-1',
                            'route_id_normalized': '91-m1-jXX-1',
                            'direction_id': '0',
                        },
                    ],
                },
            },
            osm_node_routes={
                'osm_1': [
                    {
                        'relation_id': '79742',
                        'gtfs_route_id': '91-m1-j24-1',
                        'direction_id': '1',
                    },
                ],
            },
        )
        record = MatchRecord(
            source_node=_source_stop('s_bad', 46.5221688, 6.5661288, '', '', '', 'TL'),
            osm_node=OsmNode('osm_1', 46.5222435, 6.5661495, None, None, None, None, '', '', 'stop_position', None, None, None, {}),
            match_type='distance_only_candidate',
            distance_m=8.0,
            notes='test',
        )

        problems = contradicts_route_matching_problem(ctx, record)

        assert len(problems) == 1
        assert problems[0].problem_type == 'contradicts_route_matching'
        assert problems[0].priority == 2

    def test_group_distance_partial_matching_leaves_far_outlier_unmatched(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u1', '1', 'Hub', 47.0000000, 8.0000000),
                _source_row('s2', 'u1', '2', 'Hub', 47.0005000, 8.0005000),
                _source_row('s3', 'u1', '3', 'Hub', 47.0050000, 8.0050000),
            ],
            [
                _osm_entry('o1', 47.0000600, 8.0000600, uic_ref='u1', uic_name='Hub', name='Hub'),
                _osm_entry('o2', 47.0005600, 8.0005600, uic_ref='u1', uic_name='Hub', name='Hub'),
            ],
        )

        GroupDistancePredicate().run(ctx)

        matched_sloids = {r.source_node.source_id for r in ctx.all_matches}
        assert matched_sloids == {'s1', 's2'}
        assert ctx.all_matches[0].match_type.endswith('_group_distance')
        assert ctx.all_matches[1].match_type.endswith('_group_distance')
        assert 's3' not in matched_sloids


class TestRouteMatchingAndPlatformLabels:
    def test_route_direction_decides_between_unlabelled_metro_stops(self):
        # EPFL, metro M1: no platform codes or local_ref, 35 m against 37 m for the
        # first stop; only the direction of the M1 tells the two stop positions apart.
        ctx = _build_ctx(
            [
                _source_row('1214:0:1901', '8501214', '', 'Ecublens VD, EPFL', 46.52225546745, 6.56569731991),
                _source_row('1214:0:1892', '8501214', '', 'Ecublens VD, EPFL', 46.52216882494, 6.56612880216),
            ],
            [
                _osm_entry('334288866', 46.5222435, 6.5661495, name='EPFL', uic_name='Ecublens VD, EPFL', uic_ref='8501214'),
                _osm_entry('334288827', 46.5221568, 6.5661598, name='EPFL', uic_name='Ecublens VD, EPFL', uic_ref='8501214'),
                _osm_entry('2775838598', 46.5221982, 6.5661540, name='EPFL', uic_name='Ecublens VD, EPFL', uic_ref='8501214',
                           public_transport='station', railway='station'),
            ],
            node_routes={'334288866': _osm_routes(('m1', '1')), '334288827': _osm_routes(('m1', '0'))},
            atlas_route_evidence_by_sloid={
                '1214:0:1901': _source_routes(('m1', '1')),
                '1214:0:1892': _source_routes(('m1', '0')),
            },
        )

        run_pipeline(_predicates(SWITZERLAND), ctx)

        assert sorted((r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in ctx.all_matches) == [
            ('1214:0:1892', '334288827', 'gtfs_shared_route'),
            ('1214:0:1901', '334288866', 'gtfs_shared_route'),
        ]

    def test_route_does_not_override_an_element_with_the_platform_code(self):
        # Zürich HB, Löwenstrasse: S-Bahn lines use several tracks, so track 32 shares
        # more routes with the element labelled 31 than with its own, and track 31
        # shares as many with both. An element labelled with the stop's code rules
        # out the elements labelled with other tracks.
        tracks = {'name': 'Zürich Hauptbahnhof (Löwenstrasse)', 'uic_name': 'Zürich HB Löwenstrasse', 'uic_ref': '8516144'}
        ctx = _build_ctx(
            [
                _source_row('3000:500:31', '8503000', '31', 'Zürich HB', 47.37834457128, 8.53665175625),
                _source_row('3000:500:32', '8503000', '32', 'Zürich HB', 47.37845731492, 8.53671803741),
            ],
            [
                _osm_entry('5609695629', 47.3781990, 8.5371091, local_ref='31', **tracks),
                _osm_entry('5609695630', 47.3783409, 8.5371991, local_ref='32', **tracks),
            ],
            node_routes={
                '5609695629': _osm_routes(('s8', '1'), ('s19', '1'), ('s2', '0'), ('s36', '0')),
                '5609695630': _osm_routes(('s14', '0'), ('s19', '1')),
            },
            atlas_route_evidence_by_sloid={
                '3000:500:31': _source_routes(('s8', '1'), ('s19', '1'), ('s14', '0')),
                '3000:500:32': _source_routes(('s2', '0'), ('s36', '0'), ('s8', '1')),
            },
        )

        run_pipeline(_predicates(SWITZERLAND), ctx)

        assert sorted((r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in ctx.all_matches) == [
            ('3000:500:31', '5609695629', 'gtfs_shared_route'),
            ('3000:500:32', '5609695630', 'local_ref_distance'),
        ]

    def test_labels_of_another_scheme_leave_the_decision_to_the_route(self):
        # Platform codes A and B against local_ref Nord and Süd: no candidate carries
        # the stop's code, so the labels say nothing and the direction decides,
        # although each stop is closer to the other direction's element.
        ctx = _build_ctx(
            [
                _source_row('north', 'u1', 'A', 'Stop', 47.00000, 8.00000),
                _source_row('south', 'u1', 'B', 'Stop', 47.00020, 8.00000),
            ],
            [
                _osm_entry('osm_nord', 47.00012, 8.00000, local_ref='Nord'),
                _osm_entry('osm_sued', 47.00008, 8.00000, local_ref='Süd'),
            ],
            node_routes={'osm_nord': _osm_routes(('bus', '0')), 'osm_sued': _osm_routes(('bus', '1'))},
            atlas_route_evidence_by_sloid={'north': _source_routes(('bus', '0')), 'south': _source_routes(('bus', '1'))},
        )

        GtfsRoutePredicate().run(ctx)

        assert sorted((r.source_node.source_id, r.osm_node.node_id) for r in ctx.all_matches) == [
            ('north', 'osm_nord'),
            ('south', 'osm_sued'),
        ]


class TestStaleCandidateRegression:
    def test_nearest_distance_does_not_reuse_consumed_group_representative(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u1', '', 'Stop', 47.0000000, 8.0000000),
                _source_row('s2', 'u1', '', 'Stop', 47.0002100, 8.0002100),
                _source_row('s3', 'u1', '', 'Stop', 47.0003250, 8.0003250),
            ],
            [
                _osm_entry('rep_a', 47.0000100, 8.0000100, uic_ref='u1', name='Stop', railway='tram_stop'),
                _osm_entry('sib_a', 47.0000150, 8.0000150, uic_ref='u1', name='Stop'),
                _osm_entry('rep_b', 47.0002200, 8.0002200, uic_ref='u1', name='Stop', railway='tram_stop'),
                _osm_entry('sib_b', 47.0002250, 8.0002250, uic_ref='u1', name='Stop'),
            ],
        )

        ctx.osm._group_representative = {
            'sib_a': 'rep_a',
            'sib_b': 'rep_b',
        }
        ctx.osm._group_siblings = {
            'rep_a': ('tram_stop_pair', [ctx.osm._to_osm_node(ctx.osm._all_nodes['sib_a'])]),
            'rep_b': ('tram_stop_pair', [ctx.osm._to_osm_node(ctx.osm._all_nodes['sib_b'])]),
        }

        run_pipeline(
            [
                NearestDistancePredicate(mode='single', pass_label='first'),
                NearestDistancePredicate(mode='ratio', pass_label='first'),
                NearestDistancePredicate(mode='single', pass_label='second'),
            ],
            ctx,
        )

        matched_pairs = [(record.source_node.source_id, record.osm_node.node_id, record.match_type) for record in ctx.all_matches]

        assert any(
            sloid == 's2' and osm_node_id == 'rep_b' and match_type in {'distance_only_candidate', 'distance_ratio', 'distance_only_candidate_second_pass'}
            for sloid, osm_node_id, match_type in matched_pairs
        )
        assert ('s3', 'rep_b', 'distance_only_candidate') not in matched_pairs
        assert ('s3', 'rep_b', 'distance_only_candidate_second_pass') not in matched_pairs
        assert 's3' not in {record.source_node.source_id for record in ctx.all_matches}

        assert haversine_distance(47.0003250, 8.0003250, 47.0002200, 8.0002200) < 50


class TestOsmGroupingPolicy:
    def test_uic_grouping_uses_perfect_count_branch_with_15m_reciprocal_pairs(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u_pc', '1', 'Stop PC', 47.0, 8.0),
                _source_row('s2', 'u_pc', '2', 'Stop PC', 47.0001, 8.0001),
                _source_row('s3', 'u_pc', '3', 'Stop PC', 47.0002, 8.0002),
            ],
            [
                _osm_entry('platform_1', 47.0000000, 8.0000000, uic_ref='u_pc', public_transport='platform'),
                _osm_entry('platform_2', 47.0005000, 8.0005000, uic_ref='u_pc', public_transport='platform'),
                _osm_entry('platform_3', 47.0010000, 8.0010000, uic_ref='u_pc', public_transport='platform'),
                _osm_entry('stop_1', 47.0000900, 8.0000900, uic_ref='u_pc', public_transport='stop_position'),
                _osm_entry('stop_2', 47.0005900, 8.0005900, uic_ref='u_pc', public_transport='stop_position'),
                _osm_entry('stop_3', 47.0010900, 8.0010900, uic_ref='u_pc', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(source_uic_counts={'u_pc': 3})

        assert len(ctx.osm._group_representative) == 3
        assert all(
            ctx.osm._group_siblings[rep_id][0] == 'ptv2_pair_uic_ref_equal_count'
            for rep_id in ['platform_1', 'platform_2', 'platform_3']
            if rep_id in ctx.osm._group_siblings
        )

    def test_uic_perfect_count_uses_filtered_atlas_count_only(self):
        ctx = _build_ctx(
            [
                _source_row('s_near_1', 'u_filtered', '1', 'Filtered Stop', 47.0000000, 8.0000000),
                _source_row('s_near_2', 'u_filtered', '2', 'Filtered Stop', 47.0001000, 8.0001000),
                _source_row('s_far_1', 'u_filtered', '3', 'Filtered Stop', 47.0100000, 8.0100000),
                _source_row('s_far_2', 'u_filtered', '4', 'Filtered Stop', 47.0110000, 8.0110000),
            ],
            [
                _osm_entry('platform_a', 47.0000100, 8.0000100, uic_ref='u_filtered', public_transport='platform'),
                _osm_entry('stop_a', 47.0000200, 8.0000200, uic_ref='u_filtered', public_transport='stop_position'),
                _osm_entry('platform_b', 47.0001200, 8.0001200, uic_ref='u_filtered', public_transport='platform'),
                _osm_entry('stop_b', 47.0001300, 8.0001300, uic_ref='u_filtered', public_transport='stop_position'),
            ],
        )

        # Original atlas_count is 4, but only two ATLAS rows are close to same-UIC OSM.
        ctx.osm.build_groups(
            source_uic_counts={'u_filtered': 4},
            source_uic_nearest_osm_distances={'u_filtered': [2.0, 3.0, 250.0, 270.0]},
        )

        assert len(ctx.osm._group_representative) == 2
        assert all(
            entry[0] == 'ptv2_pair_uic_ref_equal_count'
            for entry in ctx.osm._group_siblings.values()
        )

    def test_name_grouping_uses_perfect_count_branch_with_15m_reciprocal_pairs(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u_name_pc', '1', 'Name PC', 47.0, 8.0),
                _source_row('s2', 'u_name_pc', '2', 'Name PC', 47.0001, 8.0001),
            ],
            [
                _osm_entry('platform_name_1', 47.1000000, 8.1000000, name='Name PC', uic_name='Name PC', public_transport='platform'),
                _osm_entry('platform_name_2', 47.1006000, 8.1006000, name='Name PC', uic_name='Name PC', public_transport='platform'),
                _osm_entry('stop_name_1', 47.1000800, 8.1000800, name='Name PC', uic_name='Name PC', public_transport='stop_position'),
                _osm_entry('stop_name_2', 47.1006800, 8.1006800, name='Name PC', uic_name='Name PC', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(
            source_uic_counts={'u_name_pc': 2},
            source_name_to_station_ref={'Name PC': 'u_name_pc'},
        )

        assert len(ctx.osm._group_representative) == 2
        assert all(
            entry[0] == 'ptv2_pair_name_equal_count'
            for entry in ctx.osm._group_siblings.values()
        )

    def test_tram_grouping_uses_perfect_count_branch_with_15m_reciprocal_pairs(self):
        ctx = _build_ctx(
            [
                _source_row('s1', 'u_tram_pc', '1', 'Tram PC', 47.0, 8.0),
                _source_row('s2', 'u_tram_pc', '2', 'Tram PC', 47.0001, 8.0001),
            ],
            [
                _osm_entry('tram_1', 47.2000000, 8.2000000, uic_ref='u_tram_pc', railway='tram_stop', public_transport=None),
                _osm_entry('tram_2', 47.2007000, 8.2007000, uic_ref='u_tram_pc', railway='tram_stop', public_transport=None),
                _osm_entry('stop_tram_1', 47.2000900, 8.2000900, uic_ref='u_tram_pc', public_transport='stop_position'),
                _osm_entry('stop_tram_2', 47.2007900, 8.2007900, uic_ref='u_tram_pc', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(source_uic_counts={'u_tram_pc': 2})

        assert len(ctx.osm._group_representative) == 2
        assert all(
            entry[0] == 'tram_stop_pair_equal_count'
            for entry in ctx.osm._group_siblings.values()
        )

    def test_equal_count_pairing_breaks_an_exact_distance_tie_by_node_id_in_any_input_order(self):
        # sp1 is exactly as far from p1 as from p2, and p2's nearest stop position
        # is sp2. Listing p2 before p1 used to pair sp1 with p2, which is not
        # reciprocal, so the equal-count pairs were lost.
        nodes = [
            OsmNode('sp1', 47.0, 0.0, uic_ref='u_tie', public_transport='stop_position'),
            OsmNode('p1', 47.0, 0.0001, uic_ref='u_tie', public_transport='platform'),
            OsmNode('p2', 47.0, -0.0001, uic_ref='u_tie', public_transport='platform'),
            OsmNode('sp2', 47.0, -0.00015, uic_ref='u_tie', public_transport='stop_position'),
        ]
        assert haversine_distance(47.0, 0.0, 47.0, 0.0001) == haversine_distance(47.0, 0.0, 47.0, -0.0001)
        stops = [_source_row('s1', 'u_tie', '', '', 47.0, 0.0001), _source_row('s2', 'u_tie', '', '', 47.0, -0.0001)]

        for order in itertools.permutations(nodes):
            pairs = {(unit.group_kind, frozenset(member.node_id for member in unit.members))
                     for unit in match(stops, list(order), SWITZERLAND).osm_stop_units if unit.stop_kind == 'pair'}
            assert pairs == {('ptv2_pair_uic_ref_equal_count', frozenset({'p1', 'sp1'})),
                             ('ptv2_pair_uic_ref_equal_count', frozenset({'p2', 'sp2'}))}

    def test_ambiguous_station_name_is_not_anchored_in_any_input_order(self):
        # Two stations share the name "Dorf" (one stop vs two stops). The last
        # station listed used to overwrite the name→station dict and pick
        # between ptv2_pair_name_equal_count and ptv2_pair_name.
        stops = [
            _source_row('s1', '8500001', '', 'Dorf', 47.0, 8.0),
            _source_row('s2', '8500002', '', 'Dorf', 47.5, 8.5),
            _source_row('s3', '8500002', '', 'Dorf', 47.5001, 8.5),
            _source_row('s4', '8500003', '', 'Unique', 47.2, 8.2),
        ]
        nodes = [
            OsmNode('p_amb', 47.0, 8.0, uic_name='Dorf', public_transport='platform'),
            OsmNode('sp_amb', 47.00005, 8.0, uic_name='Dorf', public_transport='stop_position'),
            OsmNode('p_uniq', 47.2, 8.2, uic_name='Unique', public_transport='platform'),
            OsmNode('sp_uniq', 47.20005, 8.2, uic_name='Unique', public_transport='stop_position'),
        ]

        for source_order in itertools.permutations(stops):
            pairs = {(unit.group_kind, frozenset(member.node_id for member in unit.members))
                     for unit in match(list(source_order), nodes, SWITZERLAND).osm_stop_units
                     if unit.stop_kind == 'pair'}
            assert pairs == {('ptv2_pair_name_equal_count', frozenset({'p_uniq', 'sp_uniq'}))}

    def test_uic_grouping_accepts_incomplete_relaxed_pairs(self):
        ctx = _build_ctx(
            [_source_row('s1', 'u1', '1', 'Stop', 47.0, 8.0)],
            [
                _osm_entry('platform_1', 47.0000000, 8.0000000, uic_ref='u1', public_transport='platform'),
                _osm_entry('stop_1', 47.0000100, 8.0000100, uic_ref='u1', public_transport='stop_position'),
                _osm_entry('stop_extra', 47.0010000, 8.0010000, uic_ref='u1', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(source_uic_counts={'u1': 3})

        assert ctx.osm._group_representative == {'stop_1': 'platform_1'}
        assert ctx.osm._group_siblings['platform_1'][0] == 'ptv2_pair_uic_ref'

    def test_name_grouping_accepts_incomplete_relaxed_pairs(self):
        ctx = _build_ctx(
            [_source_row('s1', 'u_name', '1', 'Name Stop', 47.0, 8.0)],
            [
                _osm_entry('platform_name', 47.1000000, 8.1000000, name='Name Stop', uic_name='Name Stop', public_transport='platform'),
                _osm_entry('stop_name', 47.1000100, 8.1000100, name='Name Stop', uic_name='Name Stop', public_transport='stop_position'),
                _osm_entry('stop_name_extra', 47.1010000, 8.1010000, name='Name Stop', uic_name='Name Stop', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(
            source_uic_counts={'u_name': 3},
            source_name_to_station_ref={'Name Stop': 'u_name'},
        )

        assert ctx.osm._group_representative == {'stop_name': 'platform_name'}
        assert ctx.osm._group_siblings['platform_name'][0] == 'ptv2_pair_name'

    def test_tram_grouping_accepts_incomplete_relaxed_pairs_without_outlier_logic(self):
        ctx = _build_ctx(
            [_source_row('s1', 'u_tram', '1', 'Tram Stop', 47.0, 8.0)],
            [
                _osm_entry('tram_1', 47.2000000, 8.2000000, uic_ref='u_tram', railway='tram_stop', public_transport=None),
                _osm_entry('stop_tram_1', 47.2000100, 8.2000100, uic_ref='u_tram', public_transport='stop_position'),
                _osm_entry('stop_tram_extra', 47.2010000, 8.2010000, uic_ref='u_tram', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(
            source_uic_counts={'u_tram': 3},
            source_uic_nearest_osm_distances={'u_tram': [35.0, 10.0, 9.0]},
        )

        assert ctx.osm._group_representative == {'stop_tram_1': 'tram_1'}
        assert ctx.osm._group_siblings['tram_1'][0] == 'tram_stop_pair'

    def test_grouped_lookup_inherits_uic_ref_from_sibling(self):
        ctx = _build_ctx(
            [_source_row('s1', 'u_anchor', '1', 'Anchor Name', 47.0, 8.0)],
            [
                _osm_entry('platform_anchor', 47.0000000, 8.0000000, name='Anchor Name', public_transport='platform'),
                _osm_entry('stop_anchor', 47.0000100, 8.0000100, uic_ref='u_anchor', uic_name='Anchor Name', name='Anchor Name', public_transport='stop_position'),
            ],
        )

        ctx.osm.build_groups(
            source_uic_counts={'u_anchor': 1},
            source_name_to_station_ref={'Anchor Name': 'u_anchor'},
        )

        grouped = ctx.osm.get_all_unmatched_grouped('uic_ref')
        assert 'u_anchor' in grouped
        assert any(entity.node_id == 'platform_anchor' for entity in grouped['u_anchor'])


class TestNearestDistanceMultiPass:
    def test_second_single_pass_can_match_after_ratio_consumes_competitor(self):
        ctx = _build_ctx(
            [
                _source_row('s_target', 'u_aerial', '', 'Aerial', 46.11343836621, 7.30420757178),
                _source_row('s_competitor', 'u_aerial', '', 'Aerial', 46.1136200, 7.3044000),
            ],
            [
                _osm_entry(
                    'way_208449383',
                    46.1133230,
                    7.3042299,
                    public_transport='station',
                    aerialway='station',
                ),
                _osm_entry(
                    'way_208449401',
                    46.1136516,
                    7.3044201,
                    public_transport='station',
                    aerialway='station',
                ),
            ],
        )

        run_pipeline(
            [
                NearestDistancePredicate(mode='single', pass_label='first'),
                NearestDistancePredicate(mode='ratio', pass_label='first'),
                NearestDistancePredicate(mode='single', pass_label='second'),
            ],
            ctx,
        )

        by_sloid = {record.source_node.source_id: record for record in ctx.all_matches}

        assert by_sloid['s_competitor'].osm_node.node_id == 'way_208449401'
        assert by_sloid['s_competitor'].match_type == 'distance_ratio'

        assert by_sloid['s_target'].osm_node.node_id == 'way_208449383'
        assert by_sloid['s_target'].match_type == 'distance_only_candidate_second_pass'


class TestTwoSidedStopMatching:
    def test_two_sided_stop_commit_does_not_propagate_middle_node(self):
        ctx = _build_ctx(
            [
                _source_row('a1', 'u_trio', '1', 'Trio Stop', 47.3000000, 8.3000000),
                _source_row('a2', 'u_trio', '2', 'Trio Stop', 47.3002000, 8.3002000),
            ],
            [
                _osm_entry('side_rep', 47.3000000, 8.3000000, uic_ref='u_trio', public_transport='platform'),
                _osm_entry('middle', 47.3001000, 8.3001000, uic_ref='u_trio', public_transport='stop_position'),
                _osm_entry('side_other', 47.3002000, 8.3002000, uic_ref='u_trio', public_transport='platform'),
            ],
        )
        ctx.osm.build_groups(source_uic_counts={'u_trio': 2})

        rep_entity = next(e for e in ctx.osm.get_all_unmatched_grouped('uic_ref')['u_trio'] if e.node_id == 'side_other' or e.node_id == 'side_rep')
        atlas_entry = next(e for e in ctx.source.get_unmatched_records() if e.source_id == 'a1')

        ctx.commit(atlas_entry, rep_entity, 'uic_reference_one_osm', 0.0, 'test two-sided stop propagation guard')

        osm_group_prop_records = [r for r in ctx.all_matches if r.match_type == 'osm_pair_propagation']
        assert osm_group_prop_records == []
        assert ctx.osm.is_used('middle') is False

    def test_two_sided_stop_stage_matches_two_side_nodes_and_leaves_middle_unmatched(self):
        ctx = _build_ctx(
            [
                _source_row('a1', 'u_trio', '1', 'Trio Stop', 47.4000000, 8.4000000),
                _source_row('a2', 'u_trio', '2', 'Trio Stop', 47.4003000, 8.4003000),
            ],
            [
                _osm_entry('side_1', 47.4001000, 8.4001000, uic_ref='u_trio', public_transport='platform'),
                _osm_entry('middle', 47.4001500, 8.4001500, uic_ref='u_trio', public_transport='stop_position'),
                _osm_entry('side_2', 47.4002000, 8.4002000, uic_ref='u_trio', public_transport='platform'),
            ],
        )
        ctx.osm.build_groups(source_uic_counts={'u_trio': 2})

        run_pipeline([TwoSidedStopPredicate(), ReferencePredicate(), NamePredicate()], ctx)

        two_sided_records = [r for r in ctx.all_matches if r.match_type == 'uic_two_sided_stop']
        matched_osm_ids = {r.osm_node.node_id for r in two_sided_records}

        assert len(two_sided_records) == 2
        assert matched_osm_ids == {'side_1', 'side_2'}
        assert ctx.osm.is_used('middle') is False
        assert 'middle' in {n.node_id for n in ctx.osm.get_unmatched_nodes()}

    def test_two_sided_stop_tie_gives_the_smaller_key_the_smaller_side_in_any_input_order(self):
        # Both ATLAS platforms share one coordinate, so both assignments are
        # equally long. The order of the input used to choose the sides.
        nodes = [
            OsmNode('side_1', 47.40005, 8.4, uic_ref='u_trio', public_transport='platform'),
            OsmNode('middle', 47.4, 8.4, uic_ref='u_trio', public_transport='stop_position'),
            OsmNode('side_2', 47.39995, 8.4, uic_ref='u_trio', public_transport='platform'),
        ]
        stops = [_source_row('a1', 'u_trio', '', '', 47.4, 8.40005), _source_row('a2', 'u_trio', '', '', 47.4, 8.40005)]

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), SWITZERLAND)
                assert {(record.source_node.source_id, record.osm_node.node_id) for record in output.matched
                        if record.match_type == 'uic_two_sided_stop'} == {('a1', 'side_1'), ('a2', 'side_2')}

    def test_non_local_two_sided_stop_is_not_registered_and_can_fall_back_to_pair_grouping(self):
        ctx = _build_ctx(
            [
                _source_row('a1', 'u_trio', '1', 'Trio Stop', 47.5000000, 8.5000000),
                _source_row('a2', 'u_trio', '2', 'Trio Stop', 47.5003000, 8.5003000),
            ],
            [
                _osm_entry('side_near', 47.5001100, 8.5001100, uic_ref='u_trio', public_transport='platform'),
                _osm_entry('middle', 47.5001000, 8.5001000, uic_ref='u_trio', public_transport='stop_position'),
                _osm_entry('side_far', 47.5015000, 8.5015000, uic_ref='u_trio', public_transport='platform'),
            ],
        )

        ctx.osm.build_groups(source_uic_counts={'u_trio': 2})

        assert ctx.osm.get_two_sided_stop_representatives() == []
        assert ctx.osm._group_representative == {'middle': 'side_near'}
        assert ctx.osm._group_siblings['side_near'][0] == 'ptv2_pair_uic_ref'
        assert {entity.node_id for entity in ctx.osm.get_all_unmatched_grouped('uic_ref')['u_trio']} == {'side_near', 'side_far'}


class TestUncontestedRuleChoices:
    """Name, local_ref distance, and nearest-distance rules commit only uncontested choices."""

    def test_name_rule_refuses_contested_element_in_any_input_order(self):
        stops = [
            _source_row('s1', '8500001', 'A', 'Shared Stop', 47.0, 8.0),
            _source_row('s2', '8500001', 'B', 'Shared Stop', 47.0001, 8.0),
            _source_row('s_solo', '8500002', '', 'Unique Stop', 47.01, 8.0),
        ]
        nodes = [
            OsmNode('osm_shared', 47.00002, 8.0, name='Shared Stop'),
            OsmNode('osm_unique', 47.01, 8.0, name='Unique Stop'),
        ]
        profile = MatchingProfile(predicate_names=('name',))

        for source_order in itertools.permutations(stops):
            output = match(list(source_order), nodes, profile)
            assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == {
                ('s_solo', 'osm_unique', 'name_one_osm'),
            }

    def test_name_local_ref_refuses_ambiguous_osm_candidates_but_keeps_single_aliased_node(self):
        # Two distinct OSM nodes share the same name and local_ref -> refused in any order.
        stop = _source_row('s1', '8500001', 'A', 'Ambiguous Stop', 47.0, 8.0)
        ambiguous_nodes = [
            OsmNode('osm_1', 47.0, 8.0, name='Ambiguous Stop', local_ref='A'),
            OsmNode('osm_2', 47.0001, 8.0, name='Ambiguous Stop', local_ref='A'),
        ]
        profile = MatchingProfile(predicate_names=('name',))
        for node_order in itertools.permutations(ambiguous_nodes):
            output = match([stop], list(node_order), profile)
            assert output.matched == []

        # One OSM node indexed twice under Swiss preserve_name_alias_multiplicity (name == uic_name)
        # is still a single distinct element and matches via name_local_ref.
        aliased_node = OsmNode(
            'osm_alias', 47.0, 8.0, name='Alias Stop', local_ref='A',
            tags={'name': 'Alias Stop', 'uic_name': 'Alias Stop', 'local_ref': 'A'},
        )
        swiss_name_only = MatchingProfile(
            predicate_names=('name',),
            preserve_name_alias_multiplicity=True,
        )
        output = match([_source_row('s1', '8500001', 'A', 'Alias Stop', 47.0, 8.0)], [aliased_node], swiss_name_only)
        assert [(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched] == [
            ('s1', 'osm_alias', 'name_local_ref'),
        ]

    def test_local_ref_distance_refuses_contested_or_equidistant_elements_in_any_order(self):
        # far (30 m) and near (7.6 m) both want osm_x with local_ref='A'; solo stop is uncontested.
        stops = [
            _source_row('far', '8500001', 'A', 'Stop A', 47.00027, 8.0),
            _source_row('near', '8500002', 'A', 'Stop B', 47.00007, 8.0),
            _source_row('solo', '8500003', 'B', 'Stop C', 47.01, 8.0),
        ]
        nodes = [
            OsmNode('osm_x', 47.0, 8.0, local_ref='A'),
            OsmNode('osm_solo', 47.01005, 8.0, local_ref='B'),
        ]
        profile = MatchingProfile(predicate_names=('local_ref_distance',))

        for source_order in itertools.permutations(stops):
            output = match(list(source_order), nodes, profile)
            assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == {
                ('solo', 'osm_solo', 'local_ref_distance'),
            }

        # Equidistant OSM elements with identical local_ref -> refused in any node order.
        tie_stop = _source_row('tie', '8500004', 'A', 'Tie Stop', 47.0, 8.0)
        offset = 2 ** -13  # exact binary float (~9.3 m east/west at 47°N)
        tie_nodes = [
            OsmNode('osm_east', 47.0, 8.0 + offset, local_ref='A'),
            OsmNode('osm_west', 47.0, 8.0 - offset, local_ref='A'),
        ]
        for node_order in itertools.permutations(tie_nodes):
            ctx = _build_ctx([tie_stop], [
                _osm_entry(n.node_id, n.lat, n.lon, local_ref=n.local_ref) for n in node_order
            ])
            LocalRefDistancePredicate().run(ctx)
            assert ctx.all_matches == []

    def test_distance_only_candidate_refuses_contested_element_in_any_order(self):
        # far (30 m) and near (7.6 m) both see osm_x as their sole candidate within 50 m.
        stops = [
            _source_row('far', '8500001', '', 'Far Stop', 47.00027, 8.0),
            _source_row('near', '8500002', '', 'Near Stop', 47.00007, 8.0),
            _source_row('solo', '8500003', '', 'Solo Stop', 47.01, 8.0),
        ]
        nodes = [
            OsmNode('osm_x', 47.0, 8.0),
            OsmNode('osm_solo', 47.01005, 8.0),
        ]
        profile = MatchingProfile(predicate_names=('distance_only_candidate',))

        for source_order in itertools.permutations(stops):
            output = match(list(source_order), nodes, profile)
            assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == {
                ('solo', 'osm_solo', 'distance_only_candidate'),
            }

    def test_distance_ratio_refuses_contested_element_in_any_order(self):
        # Both stops pass the ratio test for osm_x (d1 ~ 2 m vs d2 ~ 30 m >= 10 m, ratio > 4).
        stops = [
            _source_row('s1', '8500001', '', 'Stop 1', 47.00001, 8.0),
            _source_row('s2', '8500002', '', 'Stop 2', 46.99998, 8.0),
        ]
        nodes = [
            OsmNode('osm_x', 47.0, 8.0),
            OsmNode('osm_far', 47.00030, 8.0),
        ]
        profile = MatchingProfile(predicate_names=('distance_ratio',))

        for source_order in itertools.permutations(stops):
            output = match(list(source_order), nodes, profile)
            assert output.matched == []


class TestSymmetricReferencePropagation:
    """Station-level one_osm and one_source shortcuts propagate group partners symmetrically."""

    def test_reference_one_osm_propagates_osm_pair_to_every_stop_in_any_input_order(self):
        stops = [
            _source_row('10004:0:119658', '8510004', '', 'Cully, Hôpital de Lavaux', 46.48900, 6.73000),
            _source_row('10004:0:60071', '8510004', '', 'Cully, Hôpital de Lavaux', 46.48912, 6.73000),
        ]
        nodes = [
            OsmNode('8517929566', 46.48901, 6.73000, uic_ref='8510004', public_transport='platform'),
            OsmNode('12137026666', 46.48904, 6.73002, uic_ref='8510004', public_transport='stop_position'),
        ]
        expected = {
            ('10004:0:119658', '8517929566', 'uic_reference_one_osm'),
            ('10004:0:119658', '12137026666', 'osm_pair_propagation'),
            ('10004:0:60071', '8517929566', 'uic_reference_one_osm'),
            ('10004:0:60071', '12137026666', 'osm_pair_propagation'),
        }

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), SWITZERLAND)
                assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == expected
                assert output.unmatched_source == []
                assert output.unmatched_osm == []

    def test_reference_one_osm_does_not_steal_already_used_pair_partner(self):
        ctx = _build_ctx(
            [
                _source_row('s1', '8510004', '', 'Stop', 46.48900, 6.73000),
                _source_row('s2', '8510004', '', 'Stop', 46.48912, 6.73000),
            ],
            [
                _osm_entry('rep', 46.48901, 6.73000, uic_ref='8510004', public_transport='platform'),
                _osm_entry('sib', 46.48904, 6.73002, uic_ref='8510004', public_transport='stop_position'),
            ],
        )
        ctx.osm._group_representative = {'sib': 'rep'}
        ctx.osm._group_siblings = {'rep': ('ptv2_pair_uic_ref', [ctx.osm._to_osm_node(ctx.osm._all_nodes['sib'])])}
        ctx.osm.mark_used('sib')

        ReferencePredicate().run(ctx)

        assert [(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in ctx.all_matches] == [
            ('s1', 'rep', 'uic_reference_one_osm'),
            ('s2', 'rep', 'uic_reference_one_osm'),
        ]
        assert ctx.osm.is_used('rep') is True

    def test_reference_one_osm_does_not_propagate_or_lock_two_sided_stop_members(self):
        ctx = _build_ctx(
            [
                _source_row('s1', '8510005', '', 'Stop', 47.40000, 8.40000),
                _source_row('s2', '8510005', '', 'Stop', 47.40010, 8.40000),
                _source_row('s3', '8510005', '', 'Stop', 47.40020, 8.40000),
            ],
            [
                _osm_entry('side_1', 47.40005, 8.40000, uic_ref='8510005', public_transport='platform'),
                _osm_entry('middle', 47.40010, 8.40000, uic_ref='8510005', public_transport='stop_position'),
                _osm_entry('side_2', 47.40015, 8.40000, uic_ref='8510005', public_transport='platform'),
            ],
        )
        ctx.osm._register_two_sided_stop(
            ctx.osm._all_nodes['side_1'], ctx.osm._all_nodes['side_2'], ctx.osm._all_nodes['middle']
        )

        ReferencePredicate().run(ctx)

        assert [(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in ctx.all_matches] == [
            ('s1', 'side_1', 'uic_reference_one_osm'),
            ('s2', 'side_1', 'uic_reference_one_osm'),
            ('s3', 'side_1', 'uic_reference_one_osm'),
        ]
        assert ctx.osm.is_used('side_1') is True
        assert ctx.osm.is_used('side_2') is False
        assert ctx.osm.is_used('middle') is False

    def test_reference_one_source_propagates_source_duplicate_to_every_osm_in_any_order(self):
        a = _source_row('a', '8510006', 'A', 'Stop', 47.0, 8.0)
        b = _source_row('b', '8510006', 'A', 'Stop', 47.0, 8.00001)
        nodes = [
            OsmNode('osm_1', 47.0, 8.0, uic_ref='8510006', public_transport='platform'),
            OsmNode('osm_2', 47.001, 8.0, uic_ref='8510006', public_transport='platform'),
        ]
        expected = {
            ('a', 'osm_1', 'uic_reference_one_source'),
            ('b', 'osm_1', 'source_duplicate_propagation'),
            ('a', 'osm_2', 'uic_reference_one_source'),
            ('b', 'osm_2', 'source_duplicate_propagation'),
        }

        for node_order in itertools.permutations(nodes):
            source = SourceState([a, b], {a.key: [a.key, b.key], b.key: [a.key, b.key]})
            output = match(source, list(node_order), SWITZERLAND)
            assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == expected
            assert output.unmatched_source == []
            assert output.unmatched_osm == []


class TestReferenceLocalRefBipartiteAssignment:
    """Station reference local_ref buckets assign by minimum total distance in any input order."""

    def test_vevey_case_picks_closer_local_ref_candidate_in_any_order(self):
        stops = [
            _source_row('1200:0:1724', '8501200', '4', 'Vevey', 46.46310, 6.84250),
            _source_row('1200:3:5', '8501200', '5', 'Vevey', 46.46300, 6.84260),
        ]
        nodes = [
            OsmNode('1122358936', 46.46322, 6.84250, uic_ref='8501200', local_ref='4', public_transport='platform'),
            OsmNode('7297156659', 46.46423, 6.84250, uic_ref='8501200', local_ref='4', public_transport='platform'),
            OsmNode('1122358937', 46.46305, 6.84260, uic_ref='8501200', local_ref='5', public_transport='platform'),
        ]
        expected = {
            ('1200:0:1724', '1122358936', 'uic_reference_local_ref'),
            ('1200:3:5', '1122358937', 'uic_reference_local_ref'),
        }

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), SWITZERLAND)
                assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == expected
                assert [n.node_id for n in output.unmatched_osm] == ['7297156659']

    def test_same_local_ref_bucket_minimizes_total_distance_in_any_order(self):
        # Two stops and two OSM nodes sharing (uic_ref, local_ref='A') on a line:
        # s1 at 0, s2 at 10; o_near at 8, o_far at 30.
        # Optimal bipartite pairing: s1->o_near (8) + s2->o_far (20) = 28 vs s1->o_far (30) + s2->o_near (2) = 32.
        stops = [
            _source_row('s1', '8501201', 'A', 'Station', 47.00000, 8.00000),
            _source_row('s2', '8501201', 'A', 'Station', 47.00010, 8.00000),
        ]
        nodes = [
            OsmNode('o_near', 47.00008, 8.00000, uic_ref='8501201', local_ref='A', public_transport='platform'),
            OsmNode('o_far', 47.00030, 8.00000, uic_ref='8501201', local_ref='A', public_transport='platform'),
        ]
        expected = {
            ('s1', 'o_near', 'uic_reference_local_ref'),
            ('s2', 'o_far', 'uic_reference_local_ref'),
        }

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), SWITZERLAND)
                assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == expected

    def test_contested_single_local_ref_goes_to_closer_stop_in_any_order(self):
        stops = [
            _source_row('far', '8501202', 'B', 'Station', 47.00030, 8.00000),
            _source_row('near', '8501202', 'B', 'Station', 47.00005, 8.00000),
        ]
        nodes = [
            OsmNode('o_b', 47.00000, 8.00000, uic_ref='8501202', local_ref='B', public_transport='platform'),
            OsmNode('o_other', 47.01000, 8.00000, uic_ref='8501202', local_ref='C', public_transport='platform'),
        ]
        profile = MatchingProfile(
            predicate_names=('reference',),
            station_reference_matching=True,
            reference_rules=SWITZERLAND.reference_rules,
        )

        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), profile)
                assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == {
                    ('near', 'o_b', 'uic_reference_local_ref'),
                }

    def test_local_ref_exact_distance_tie_is_deterministic_in_any_order(self):
        stops = [
            _source_row('s1', '8501203', '1', 'Station', 47.00000, 8.00000),
            _source_row('s2', '8501203', '1', 'Station', 47.00000, 8.00000),
        ]
        nodes = [
            OsmNode('osm_a', 47.00010, 8.00000, uic_ref='8501203', local_ref='1', public_transport='platform'),
            OsmNode('osm_b', 46.99990, 8.00000, uic_ref='8501203', local_ref='1', public_transport='platform'),
        ]
        expected = None
        for source_order in itertools.permutations(stops):
            for node_order in itertools.permutations(nodes):
                output = match(list(source_order), list(node_order), SWITZERLAND)
                result = {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched}
                if expected is None:
                    expected = result
                assert result == expected

    def test_local_ref_reference_has_no_distance_limit(self):
        stops = [
            _source_row('s1', '8501204', '1', 'Station', 47.00000, 8.00000),
            _source_row('s2', '8501204', '2', 'Station', 47.00000, 8.00000),
        ]
        # ~556 m away (well beyond max_distance=50 m and long_distance=150 m)
        nodes = [
            OsmNode('osm_1', 47.00500, 8.00000, uic_ref='8501204', local_ref='1', public_transport='platform'),
            OsmNode('osm_2', 47.00600, 8.00000, uic_ref='8501204', local_ref='2', public_transport='platform'),
        ]
        profile = MatchingProfile(
            predicate_names=('reference',),
            station_reference_matching=True,
            reference_rules=SWITZERLAND.reference_rules,
        )

        output = match(stops, nodes, profile)
        assert {(r.source_node.source_id, r.osm_node.node_id, r.match_type) for r in output.matched} == {
            ('s1', 'osm_1', 'uic_reference_local_ref'),
            ('s2', 'osm_2', 'uic_reference_local_ref'),
        }

    def test_stop_scoped_reference_refuses_ambiguous_local_ref(self):
        from osm_public_transport_matcher import Reference, ReferenceRule

        profile = MatchingProfile(
            predicate_names=('reference',),
            reference_rules=(ReferenceRule('feed-stop', 'gtfs:stop_id', scope='stop'),),
        )
        stops = [
            SourceStop('feed', 's1', 47.0, 8.0, platform_code='1', references=(Reference('feed-stop', 'X', scope='stop'),)),
        ]
        nodes = [
            OsmNode('osm_1', 47.0, 8.0, local_ref='1', tags={'gtfs:stop_id': 'X'}),
            OsmNode('osm_2', 47.001, 8.0, local_ref='1', tags={'gtfs:stop_id': 'X'}),
        ]

        output = match(stops, nodes, profile)
        assert output.matched == []
