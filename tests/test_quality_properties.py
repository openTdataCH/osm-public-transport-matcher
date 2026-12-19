"""Generated cases check serialization, one-to-one matching, distance allocation and the coordinate domain."""
from collections import defaultdict
import gzip
import itertools
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import event, example, given, settings, strategies as st
import pytest

from osm_public_transport_matcher import MatchingProfile, OsmNode, Reference, SourceStop, match, write_bundle
from osm_public_transport_matcher.core.predicates.distance_matching import bipartite_match_max_cardinality
from osm_public_transport_matcher.core.state import SourceState
from osm_public_transport_matcher.core.utils.common import haversine_distance
from osm_public_transport_matcher.profiles import SWITZERLAND
from osm_public_transport_matcher.results import InvalidResult, validate_bundle, validate_output
from osm_public_transport_matcher.results.bundle import SECTIONS, _json_value, _sections
from osm_public_transport_matcher.results.validation import validate_records
from tests.invariants import check_duplicate_and_pair_invariants, check_duplicate_problem_invariants

NAMESPACE = st.text(min_size=1, max_size=20).filter(lambda text: ":" not in text)
SOURCE_ID = st.text(min_size=1, max_size=20)


def _wire_records(result):
    return {section: [_json_value(row) for row in rows] for section, rows in _sections(result).items()}


def _read_rows(bundle, section):
    with gzip.open(bundle / f"{section}.jsonl.gz", "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


@settings(max_examples=50, deadline=None, derandomize=True)
@given(namespace=NAMESPACE, source_ids=st.lists(SOURCE_ID, min_size=1, max_size=3, unique=True),
       first_osm_id=st.integers(1, 10**12), kind=st.sampled_from(["node", "way", "relation"]),
       lat=st.floats(min_value=-80, max_value=80, allow_nan=False, allow_infinity=False),
       lon=st.floats(min_value=-170, max_value=170, allow_nan=False, allow_infinity=False))
def test_bundle_roundtrip_preserves_every_section_and_identity(namespace, source_ids, first_osm_id, kind, lat, lon):
    # Each stop shares its spot and name with one OSM element, about 110 m from the next pair.
    stops = [SourceStop(namespace, source_id, lat + i / 1000, lon, name=f"Stop {i}")
             for i, source_id in enumerate(source_ids)]
    nodes = [OsmNode(str(first_osm_id + i), lat + i / 1000, lon, name=f"Stop {i}", element_type=kind)
             for i in range(len(source_ids))]
    result = match(stops, nodes)
    with TemporaryDirectory() as temporary:
        bundle = write_bundle(result, Path(temporary) / "result")
        manifest = validate_bundle(bundle)
        written = {section: _read_rows(bundle, section) for section in SECTIONS}
    # Built after writing: write_bundle adds the quality metrics to the result's extensions.
    expected = {section: json.loads(json.dumps(rows)) for section, rows in _wire_records(result).items()}
    assert written == expected
    assert manifest["files"]["matches"]["rows"] == len(source_ids)
    assert {(row["source_key"], row["osm_key"]) for row in written["matches"]} == {
        (f"{namespace}:{source_id}", f"osm:{kind}:{first_osm_id + i}") for i, source_id in enumerate(source_ids)}


NEARBY = st.integers(-3, 3)  # steps of 1/10000 degree: at most about 40 m apart, inside max_distance
NAMES = st.sampled_from(["", "Alpha", "Beta"])
STATION_REFS = st.sampled_from(["", "8503000", "8503001"])
PLATFORM_CODES = st.sampled_from(["", "A", "B"])
ROLES = st.sampled_from([None, "platform", "stop_position"])


def _source_stop(draw, source_id, lat, lon, station_ref):
    references = (Reference("uic", station_ref, scope="station"),) if station_ref else ()
    return SourceStop("atlas", source_id, lat, lon, name=draw(NAMES), station_ref=station_ref,
                      platform_code=draw(PLATFORM_CODES), references=references)


@st.composite
def competing_stops(draw):
    """Stops and OSM elements close enough to compete, sharing names, station refs and platform codes."""
    def position():
        north = draw(st.sampled_from([0, 0, 0, 100]))  # one point in four lies about 1 km away
        return 47.37 + (north + draw(NEARBY)) / 10000, 8.54 + draw(NEARBY) / 10000

    sources = [_source_stop(draw, f"s{i}", *position(), draw(STATION_REFS)) for i in range(draw(st.integers(1, 6)))]
    nodes = [OsmNode(str(j), *position(), name=draw(NAMES) or None, uic_ref=draw(STATION_REFS) or None,
                     local_ref=draw(PLATFORM_CODES) or None, public_transport=draw(ROLES))
             for j in range(1, draw(st.integers(0, 6)) + 1)]
    # Random inputs almost never build an OSM pair or a two-sided stop, so sometimes add a
    # station laid out as one: a platform and its stop_position 7.5 m apart with the station's
    # one stop, or a stop_position between two platforms 11 m away with its two stops.
    layout = draw(st.sampled_from(["none", "pair", "two_sided_stop"]))
    if layout != "none":
        lat, lon = position()
        members = ([("platform", 0, 0), ("stop_position", 0, 1)] if layout == "pair"
                   else [("platform", -1, 0), ("stop_position", 0, 0), ("platform", 1, 0)])
        nodes += [OsmNode(str(100 + k), lat + north / 10000, lon + east / 10000, uic_ref="8503009", public_transport=role)
                  for k, (role, north, east) in enumerate(members)]
        sources += [_source_stop(draw, f"t{k}", lat + draw(st.integers(-1, 1)) / 10000,
                                 lon + draw(st.integers(-1, 1)) / 10000, "8503009")
                    for k in range(1 if layout == "pair" else 2)]
    duplicates = {}
    if len(sources) >= 2 and draw(st.booleans()):
        members = sorted(draw(st.sets(st.sampled_from([stop.key for stop in sources]), min_size=2, max_size=3)))
        duplicates = {members[0]: members}
    return sources, nodes, duplicates


@pytest.mark.parametrize("profile", [MatchingProfile(), SWITZERLAND], ids=["generic", "switzerland"])
@settings(max_examples=250, deadline=None, derandomize=True)
@given(scenario=competing_stops())
def test_matching_classifies_every_entity_once_and_links_one_to_one(profile, scenario):
    sources, nodes, duplicates = scenario
    result = match(SourceState(sources, duplicate_key_map=duplicates), nodes, profile)
    validate_output(result)
    matched_source = {pair.source_node.key for pair in result.matched}
    matched_osm = {pair.osm_node.key for pair in result.matched}
    unmatched_source = {stop.key for stop in result.unmatched_source}
    unmatched_osm = {node.key for node in result.unmatched_osm}
    assert matched_source.isdisjoint(unmatched_source)
    assert matched_osm.isdisjoint(unmatched_osm)
    assert matched_source | unmatched_source == {stop.key for stop in sources}
    assert matched_osm | unmatched_osm == {node.key for node in nodes}

    for pair in result.matched:
        event(f"rule: {pair.match_type}")
        source, osm = pair.source_node, pair.osm_node
        assert pair.distance_m == pytest.approx(haversine_distance(source.lat, source.lon, osm.lat, osm.lon), abs=0.01)
    for unit in result.osm_stop_units:
        event(f"OSM stop unit: {unit.stop_kind}")

    # Count a source duplicate group as one stop and an OSM pair as one element. Each
    # link is then one-to-one, except at stations where the reference shortcut links
    # the only element to every stop (one_osm) or the only stop to every element (one_source).
    def stop_of(key):
        return result.duplicate_key_map.get(key, [key])[0]
    element_of = {member.node_id: unit.representative_node_id if unit.stop_kind == "pair" else member.node_id
                  for unit in result.osm_stop_units for member in unit.members}
    stops_by_element, elements_by_stop = defaultdict(set), defaultdict(set)
    shared_elements, shared_stops = set(), set()
    for pair in result.matched:
        stop, element = stop_of(pair.source_node.key), element_of[pair.osm_node.node_id]
        stops_by_element[element].add(stop)
        elements_by_stop[stop].add(element)
        if pair.match_type.endswith("_reference_one_osm"):
            shared_elements.add(element)
        if pair.match_type.endswith("_reference_one_source"):
            shared_stops.add(stop)
    for element, stops in stops_by_element.items():
        assert element in shared_elements or len(stops) == 1, f"OSM element {element} linked to stops {sorted(stops)}"
    for stop, elements in elements_by_stop.items():
        assert stop in shared_stops or len(elements) == 1, f"Stop {stop} linked to OSM elements {sorted(elements)}"


@st.composite
def competing_stops_with_sloids(draw):
    """Competing stops (including pair and two-sided layouts) with randomized ref:sloid tags."""
    sources, nodes, duplicates = draw(competing_stops())
    sloid_sources = []
    sloid_values = []
    for idx, stop in enumerate(sources):
        sloid = f"ch:1:sloid:3000:0:{idx + 1}"
        sloid_values.append(sloid)
        sloid_sources.append(SourceStop(
            stop.namespace,
            sloid,
            stop.lat,
            stop.lon,
            name=stop.name,
            station_ref=stop.station_ref,
            platform_code=stop.platform_code,
            references=(Reference("sloid", sloid), *stop.references),
        ))
    key_map = {old.key: new.key for old, new in zip(sources, sloid_sources)}
    remapped_duplicates = {
        key_map[leader]: [key_map[member] for member in members]
        for leader, members in duplicates.items()
    }
    sloid_choices = [None, None, None, "ch:1:sloid:3000", "ch:1:sloid:3000:0:999", "8503000", *sloid_values]
    if len(sloid_values) >= 2:
        sloid_choices.append(f"{sloid_values[0]};{sloid_values[1]}")
    tagged_nodes = []
    for node in nodes:
        sloid_tag = draw(st.sampled_from(sloid_choices))
        tags = dict(node.tags)
        if sloid_tag is not None:
            tags["ref:sloid"] = sloid_tag
        tagged_nodes.append(OsmNode(
            node.node_id,
            node.lat,
            node.lon,
            name=node.name,
            uic_ref=node.uic_ref,
            local_ref=node.local_ref,
            public_transport=node.public_transport,
            tags=tags,
        ))
    return sloid_sources, tagged_nodes, remapped_duplicates


@settings(max_examples=200, deadline=None, derandomize=True)
@given(scenario=competing_stops_with_sloids())
def test_competing_stops_with_identifiers_always_validate(scenario):
    sources, nodes, duplicates = scenario
    result = match(SourceState(sources, duplicate_key_map=duplicates), nodes, SWITZERLAND)
    validate_output(result)
    with TemporaryDirectory() as temporary:
        validate_bundle(write_bundle(result, Path(temporary) / "result"))


def _canonical_match_view(output):
    matched = frozenset((r.source_node.key, r.osm_node.key, r.match_type) for r in output.matched)
    units = frozenset(
        (
            u.stop_kind,
            u.group_kind,
            u.representative_node_id,
            frozenset((m.node_id, m.member_role) for m in u.members),
        )
        for u in output.osm_stop_units
    )
    unmatched_source = frozenset(stop.key for stop in output.unmatched_source)
    unmatched_osm = frozenset(node.key for node in output.unmatched_osm)
    return matched, units, unmatched_source, unmatched_osm


@pytest.mark.parametrize("profile", [MatchingProfile(), SWITZERLAND], ids=["generic", "switzerland"])
@settings(max_examples=200, deadline=None, derandomize=True)
@given(data=st.data(), scenario=competing_stops())
def test_matching_and_stop_units_are_permutation_invariant(profile, data, scenario):
    sources, nodes, duplicates = scenario
    perm_sources = data.draw(st.permutations(sources))
    perm_nodes = data.draw(st.permutations(nodes))

    baseline = match(SourceState(sources, duplicate_key_map=duplicates), nodes, profile)
    shuffled = match(SourceState(perm_sources, duplicate_key_map=duplicates), perm_nodes, profile)
    assert _canonical_match_view(shuffled) == _canonical_match_view(baseline)


GRID_POINT = st.tuples(st.integers(-5, 5), st.integers(-5, 5))  # steps of about 11 m north and 7.5 m east


# Distance 0 is exact in both distance formulas, so this pins "a pair exactly at the cap is inside it".
@example(source_points=[(0, 0)], osm_points=[(0, 0)], cap=0)
@settings(max_examples=1000, deadline=None, derandomize=True)
@given(source_points=st.lists(GRID_POINT, max_size=4), osm_points=st.lists(GRID_POINT, max_size=4),
       cap=st.integers(0, 90))
def test_distance_allocator_pairs_as_many_as_possible_at_the_smallest_total_distance(source_points, osm_points, cap):
    sources = [SourceStop("p", str(i), 47 + north / 10000, 8 + east / 10000) for i, (north, east) in enumerate(source_points)]
    nodes = [OsmNode(str(i), 47 + north / 10000, 8 + east / 10000) for i, (north, east) in enumerate(osm_points)]
    pairs = bipartite_match_max_cardinality(sources, nodes, cap)
    distance = [[haversine_distance(source.lat, source.lon, node.lat, node.lon) for node in nodes] for source in sources]
    assert len({source for source, _, _ in pairs}) == len(pairs)
    assert len({osm for _, osm, _ in pairs}) == len(pairs)
    for source, osm, reported in pairs:
        assert reported <= cap
        assert reported == pytest.approx(distance[source][osm], abs=1e-6)
    # Exhaustive oracle, intentionally independent of the optimizer: the most pairs
    # within the cap, then the smallest total distance among those pairings.
    best_count, best_total = 0, 0.0
    for size in range(1, min(len(sources), len(nodes)) + 1):
        for left in itertools.combinations(range(len(sources)), size):
            for right in itertools.permutations(range(len(nodes)), size):
                if all(distance[i][j] <= cap for i, j in zip(left, right)):
                    total = sum(distance[i][j] for i, j in zip(left, right))
                    if size > best_count or total < best_total:
                        best_count, best_total = size, total
    assert len(pairs) == best_count
    assert sum(reported for _, _, reported in pairs) == pytest.approx(best_total, abs=1e-6)


@pytest.mark.parametrize("section", ["source_stops", "osm_nodes"])
@pytest.mark.parametrize("coordinate,limit", [("lat", 90.0), ("lon", 180.0)])
@settings(max_examples=30, deadline=None, derandomize=True)
@given(data=st.data())
def test_wire_schema_rejects_non_numeric_nonfinite_and_out_of_range_positions(section, coordinate, limit, data):
    beyond = math.nextafter(limit, math.inf)
    invalid = data.draw(st.one_of(
        st.sampled_from([True, False, None, "47", math.nan, math.inf, -math.inf, beyond, -beyond]),
        st.floats(min_value=beyond, max_value=1e10),
        st.floats(min_value=-1e10, max_value=-beyond),
    ), label="invalid coordinate")
    records = _wire_records(match([SourceStop("p", "one", 47, 8)], [OsmNode("1", 47, 8)]))
    records[section][0][coordinate] = invalid
    with pytest.raises(InvalidResult, match="coordinates"):
        validate_records(records)


@pytest.mark.parametrize("section", ["source_stops", "osm_nodes"])
@pytest.mark.parametrize("coordinate,endpoint", [("lat", -90.0), ("lat", 90.0), ("lon", -180.0), ("lon", 180.0)])
def test_wire_coordinate_domain_includes_endpoints_but_not_adjacent_values(section, coordinate, endpoint):
    records = _wire_records(match([SourceStop("p", "one", 0, 0)], [OsmNode("1", 0, 0)]))
    records[section][0][coordinate] = endpoint
    validate_records(records)
    records[section][0][coordinate] = math.nextafter(endpoint, math.copysign(math.inf, endpoint))
    with pytest.raises(InvalidResult, match="coordinates"):
        validate_records(records)


def _swiss_dup_stop(sloid, lat, lon, uic="8503009", code="A", name="Station"):
    return SourceStop(
        "atlas", sloid, lat, lon, name=name, platform_code=code, station_ref=uic,
        references=(Reference("sloid", sloid, "stop"), Reference("uic", uic, "station")),
    )


def _gtfs_line(route_id="line_1"):
    return {"gtfs": [{"route_id": route_id, "route_name_short": "1", "direction_id": "0", "direction_name": "North"}]}


@st.composite
def duplicate_group_scenarios(draw):
    """Swiss duplicate groups across pair, one-source and mixed layouts with ref:sloid tags and GTFS lines."""
    layout = draw(st.sampled_from(["group_on_pair", "group_one_source", "two_elements"]))
    group_size = draw(st.integers(2, 3))
    lat, lon = 47.37, 8.54
    sloids = [f"ch:1:sloid:9000:0:{i + 1}" for i in range(group_size)]
    stops = [
        _swiss_dup_stop(sloid, lat + draw(st.integers(-1, 1)) / 10000, lon + draw(st.integers(-1, 1)) / 10000)
        for sloid in sloids
    ]
    duplicates = {stops[0].key: [stop.key for stop in stops]}

    gtfs_count = draw(st.integers(0, min(2, group_size)))
    gtfs_indices = draw(st.sets(st.sampled_from(range(group_size)), min_size=gtfs_count, max_size=gtfs_count))
    route_evidence = {stops[i].key: _gtfs_line(f"line_{i}") for i in sorted(gtfs_indices)}

    tag_pattern = draw(st.sampled_from(["none", "one", "split", "multi_on_one", "far", "overlap_pair"]))
    base_tags = [{} for _ in range(2)]
    if tag_pattern == "one":
        who = draw(st.integers(0, group_size - 1))
        where = draw(st.sampled_from([0, 1, 2]))
        if where in (0, 2):
            base_tags[0]["ref:sloid"] = sloids[who]
        if where in (1, 2):
            base_tags[1]["ref:sloid"] = sloids[who]
    elif tag_pattern == "split":
        base_tags[0]["ref:sloid"] = sloids[0]
        base_tags[1]["ref:sloid"] = sloids[1]
    elif tag_pattern == "multi_on_one":
        base_tags[0]["ref:sloid"] = f"{sloids[0]};{sloids[1]}"
    elif tag_pattern == "far":
        base_tags[0]["ref:sloid"] = sloids[0]
    elif tag_pattern == "overlap_pair":
        base_tags[0]["ref:sloid"] = sloids[0]
        base_tags[1]["ref:sloid"] = f"{sloids[0]};{sloids[1]}"

    far_offset = 0.01 if tag_pattern == "far" else 0.0  # ~1.1 km (> long_distance)
    if layout == "group_on_pair":
        nodes = [
            OsmNode("100", lat + far_offset, lon, uic_ref="8503009", local_ref="A",
                    public_transport="platform", tags=base_tags[0]),
            OsmNode("101", lat + far_offset, lon + 0.00005, uic_ref="8503009", local_ref="A",
                    public_transport="stop_position", tags=base_tags[1]),
        ]
    elif layout == "group_one_source":
        nodes = [
            OsmNode("100", lat + far_offset, lon, uic_ref="8503009", local_ref="A",
                    public_transport="platform", tags=base_tags[0]),
            OsmNode("101", lat + far_offset + 0.0003, lon, uic_ref="8503009", local_ref="A",
                    public_transport="platform", tags=base_tags[1]),
        ]
    else:
        nodes = [
            OsmNode("100", lat + far_offset, lon, uic_ref="8503009", local_ref="A",
                    public_transport="platform", tags=base_tags[0]),
            OsmNode("101", lat + 0.0002, lon + 0.0002, uic_ref="8503009", local_ref="B",
                    public_transport="platform", tags=base_tags[1]),
        ]
        # Add a second station stop so one_source does not trigger here.
        stops.append(_swiss_dup_stop("ch:1:sloid:9000:0:99", lat + 0.0002, lon + 0.0002, code="B"))

    return stops, nodes, duplicates, route_evidence, layout, tag_pattern, gtfs_count


def _pinned_duplicate_scenarios():
    """Explicit Swiss shapes: Trap 8, missing 4th corner, one-source copy, Lyss-style split, overlap pair."""
    a, b = _swiss_dup_stop("ch:1:sloid:77003:0:2", 47.0, 8.0), _swiss_dup_stop("ch:1:sloid:77003:0:3", 47.0, 8.00001)
    dup = {a.key: [a.key, b.key]}
    return [
        # Missing 4th corner: untagged group on an OSM pair, GTFS on second member.
        ([a, b], [
            OsmNode("1", 47.0, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform"),
            OsmNode("2", 47.0, 8.00004, uic_ref="8503009", local_ref="A", public_transport="stop_position"),
        ], dup, {b.key: _gtfs_line()}, "group_on_pair", "none", 1),
        # Trap 8: two OSM elements both carry first member's SLOID; second member is untagged.
        ([a, b], [
            OsmNode("1", 47.0, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform",
                    tags={"ref:sloid": a.source_id}),
            OsmNode("2", 47.0, 8.00004, uic_ref="8503009", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": a.source_id}),
        ], dup, {a.key: _gtfs_line()}, "group_on_pair", "one", 1),
        # Stage 3 uic_reference_one_source copy: one group, two separate OSM elements.
        ([a, b], [
            OsmNode("1", 47.0, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform"),
            OsmNode("2", 47.0003, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform"),
        ], dup, {a.key: _gtfs_line()}, "group_one_source", "none", 1),
        # Lyss-style split: each member tagged on its own element.
        ([a, b], [
            OsmNode("1", 47.0, 8.0, uic_ref="8503009", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": a.source_id}),
            OsmNode("2", 47.0001, 8.0, uic_ref="8503009", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": b.source_id}),
        ], dup, {a.key: _gtfs_line()}, "group_one_source", "split", 1),
        # Overlap pair: one node has A, nearby stop_position has A;B.
        ([a, b], [
            OsmNode("1", 47.0, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform",
                    tags={"ref:sloid": a.source_id}),
            OsmNode("2", 47.0, 8.00004, uic_ref="8503009", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": f"{a.source_id};{b.source_id}"}),
        ], dup, {a.key: _gtfs_line()}, "group_on_pair", "overlap_pair", 1),
    ]


@pytest.mark.parametrize("pinned", _pinned_duplicate_scenarios(),
                         ids=["missing_4th_corner", "trap_8", "one_source_copy", "lyss_split", "overlap_pair"])
def test_pinned_swiss_duplicate_shapes_satisfy_invariants(pinned):
    stops, nodes, duplicates, route_evidence, *_ = pinned
    result = match(SourceState(stops, duplicate_key_map=duplicates, route_evidence_by_key=route_evidence), nodes, SWITZERLAND)
    validate_output(result)
    records = _wire_records(result)
    assert check_duplicate_and_pair_invariants(records, SWITZERLAND) == []
    assert check_duplicate_problem_invariants(records) == []


@settings(max_examples=200, deadline=None, derandomize=True)
@given(scenario=duplicate_group_scenarios())
def test_duplicate_group_and_problem_invariants(scenario):
    stops, nodes, duplicates, route_evidence, layout, tag_pattern, gtfs_count = scenario
    event(f"layout={layout}")
    event(f"tag_pattern={tag_pattern}")
    event(f"gtfs_count={gtfs_count}")
    result = match(SourceState(stops, duplicate_key_map=duplicates, route_evidence_by_key=route_evidence), nodes, SWITZERLAND)
    validate_output(result)
    records = _wire_records(result)
    assert check_duplicate_and_pair_invariants(records, SWITZERLAND) == []
    assert check_duplicate_problem_invariants(records) == []


@settings(max_examples=100, deadline=None, derandomize=True)
@given(data=st.data(), scenario=duplicate_group_scenarios())
def test_duplicate_group_scenarios_are_permutation_invariant(data, scenario):
    stops, nodes, duplicates, route_evidence, *_ = scenario
    perm_stops = data.draw(st.permutations(stops))
    perm_nodes = data.draw(st.permutations(nodes))
    baseline = match(SourceState(stops, duplicate_key_map=duplicates, route_evidence_by_key=route_evidence), nodes, SWITZERLAND)
    shuffled = match(SourceState(perm_stops, duplicate_key_map=duplicates, route_evidence_by_key=route_evidence), perm_nodes, SWITZERLAND)
    assert _canonical_match_view(shuffled) == _canonical_match_view(baseline)


def test_exhaustive_two_member_group_on_pair():
    """Check every tagging and GTFS combination for a 2-member duplicate group on a 2-element OSM pair."""
    s1 = _swiss_dup_stop("ch:1:sloid:8000:0:1", 47.0, 8.0)
    s2 = _swiss_dup_stop("ch:1:sloid:8000:0:2", 47.0, 8.00001)
    dup = {s1.key: [s1.key, s2.key]}
    tag_options = [None, s1.source_id, s2.source_id, f"{s1.source_id};{s2.source_id}"]
    gtfs_options = [{}, {s1.key: _gtfs_line()}, {s2.key: _gtfs_line()}, {s1.key: _gtfs_line(), s2.key: _gtfs_line()}]

    for tag_a, tag_b, far, route_evidence in itertools.product(tag_options, tag_options, (False, True), gtfs_options):
        offset = 0.01 if far else 0.0
        nodes = [
            OsmNode("1", 47.0 + offset, 8.0, uic_ref="8503009", local_ref="A", public_transport="platform",
                    tags={"ref:sloid": tag_a} if tag_a else {}),
            OsmNode("2", 47.0 + offset, 8.00004, uic_ref="8503009", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": tag_b} if tag_b else {}),
        ]
        result = match(SourceState([s1, s2], duplicate_key_map=dup, route_evidence_by_key=route_evidence), nodes, SWITZERLAND)
        validate_output(result)
        records = _wire_records(result)
        assert check_duplicate_and_pair_invariants(records, SWITZERLAND) == [], (tag_a, tag_b, far, route_evidence)
        assert check_duplicate_problem_invariants(records) == [], (tag_a, tag_b, far, route_evidence)


@st.composite
def osm_pair_identifier_scenarios(draw):
    """PTv2 and tram pairs combined with multi-platform, station-prefix, far, malformed, and split ref:sloid tags."""
    lat, lon = 47.37, 8.54
    s_a1 = _swiss_dup_stop("ch:1:sloid:9500:0:1", lat, lon, uic="8509500", code="A")
    s_a2 = _swiss_dup_stop("ch:1:sloid:9500:0:2", lat, lon + 0.00001, uic="8509500", code="A")
    s_b = _swiss_dup_stop("ch:1:sloid:9500:0:3", lat + 0.0002, lon, uic="8509500", code="B")
    stops = [s_a1, s_a2, s_b] if draw(st.booleans()) else [s_a1, s_b]
    duplicates = {s_a1.key: [s_a1.key, s_a2.key]} if len(stops) == 3 else {}

    tag_choices = [
        None,
        s_a1.source_id,
        s_b.source_id,
        f"{s_a1.source_id};{s_a2.source_id}" if len(stops) == 3 else s_a1.source_id,
        f"{s_a1.source_id};{s_b.source_id}",      # multi-platform (Croix/Lutry or island platform)
        "ch:1:sloid:9500",                         # station prefix
        "8509500",                                 # malformed (UIC in ref:sloid)
        "ch:1:sloid:9500:0:999",                   # unknown
    ]
    tag_1 = draw(st.sampled_from(tag_choices))
    tag_2 = draw(st.sampled_from(tag_choices))
    kind = draw(st.sampled_from(["ptv2", "tram"]))
    boundary_far = draw(st.booleans())
    dlat = 0.0013 if boundary_far else 0.0
    if kind == "ptv2":
        nodes = [
            OsmNode("200", lat + dlat, lon, uic_ref="8509500", local_ref="A", public_transport="platform",
                    tags={"ref:sloid": tag_1} if tag_1 else {}),
            OsmNode("201", lat + dlat + 0.00008, lon, uic_ref="8509500", local_ref="A", public_transport="stop_position",
                    tags={"ref:sloid": tag_2} if tag_2 else {}),
        ]
    else:
        nodes = [
            OsmNode("200", lat + dlat, lon, uic_ref="8509500", railway="tram_stop", public_transport="stop_position",
                    tags={"ref:sloid": tag_1} if tag_1 else {}),
            OsmNode("201", lat + dlat + 0.00005, lon, uic_ref="8509500", public_transport="stop_position",
                    tags={"ref:sloid": tag_2} if tag_2 else {}),
        ]
    return stops, nodes, duplicates, kind


@settings(max_examples=200, deadline=None, derandomize=True)
@given(data=st.data(), scenario=osm_pair_identifier_scenarios())
def test_osm_pair_consistency_invariant_and_permutation_invariance(data, scenario):
    stops, nodes, duplicates, kind = scenario
    event(f"pair_kind={kind}")
    baseline = match(SourceState(stops, duplicate_key_map=duplicates), nodes, SWITZERLAND)
    validate_output(baseline)
    records = _wire_records(baseline)
    assert check_duplicate_and_pair_invariants(records, SWITZERLAND) == []
    assert check_duplicate_problem_invariants(records) == []

    perm_stops = data.draw(st.permutations(stops))
    perm_nodes = data.draw(st.permutations(nodes))
    shuffled = match(SourceState(perm_stops, duplicate_key_map=duplicates), perm_nodes, SWITZERLAND)
    assert _canonical_match_view(shuffled) == _canonical_match_view(baseline)


