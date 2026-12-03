"""Reusable invariant checker over serialized result-bundle records."""
from __future__ import annotations

from collections import defaultdict
import gzip
import json
from pathlib import Path

from osm_public_transport_matcher.core.identifiers import IdentifierIndex
from osm_public_transport_matcher.core.models import OsmNode, Reference, SourceStop
from osm_public_transport_matcher.profiles import SWITZERLAND


def read_bundle_records(bundle_dir: str | Path) -> dict[str, list[dict]]:
    """Load the sections needed by the duplicate and pair invariant checker."""
    bundle_dir = Path(bundle_dir)
    records = {}
    for section in ("source_stops", "osm_nodes", "matches", "unmatched", "groups", "problems"):
        with gzip.open(bundle_dir / f"{section}.jsonl.gz", "rt", encoding="utf-8") as handle:
            records[section] = [json.loads(line) for line in handle]
    return records


def _reconstruct_source_stop(row: dict) -> SourceStop:
    references = tuple(
        Reference(ref["namespace"], ref["value"], ref.get("scope", "stop"))
        for ref in row.get("references", ())
    )
    return SourceStop(
        namespace=row["namespace"],
        source_id=row["source_id"],
        lat=row["lat"],
        lon=row["lon"],
        name=row.get("name", ""),
        platform_code=row.get("platform_code", ""),
        station_ref=row.get("station_ref", ""),
        operator=row.get("operator", ""),
        operator_id=row.get("operator_id", ""),
        operator_name=row.get("operator_name", ""),
        references=references,
    )


def _reconstruct_osm_node(row: dict) -> OsmNode:
    return OsmNode(
        node_id=row["node_id"],
        lat=row["lat"],
        lon=row["lon"],
        local_ref=row.get("local_ref"),
        name=row.get("name"),
        uic_name=row.get("uic_name"),
        uic_ref=row.get("uic_ref"),
        network=row.get("network", ""),
        operator=row.get("operator", ""),
        public_transport=row.get("public_transport"),
        railway=row.get("railway"),
        amenity=row.get("amenity"),
        aerialway=row.get("aerialway"),
        tags=row.get("tags", {}),
        element_type=row.get("element_type", "node"),
        station_reference=row.get("station_reference"),
        lifecycle=row.get("lifecycle"),
        identifier_only=bool(row.get("identifier_only", False)),
    )


def check_duplicate_and_pair_invariants(records: dict[str, list[dict]], profile=SWITZERLAND) -> list[str]:
    """Check invariants 1-4 from ATLAS_DUPLICATE_PLAN.md on bundle rows.

    Returns a list of violation descriptions (empty when every invariant holds).
    ``identifier_only`` OSM elements (e.g. platform ways kept only for ref:sloid)
    are additive tag-only links outside stop matching and are excluded here.
    """
    violations: list[str] = []

    source_stops = {row["key"]: _reconstruct_source_stop(row) for row in records["source_stops"]}
    osm_by_key = {row["key"]: _reconstruct_osm_node(row) for row in records["osm_nodes"]}
    osm_by_id = {node.node_id: key for key, node in osm_by_key.items()}
    eligible_osm_keys = {
        key for key, node in osm_by_key.items()
        if not node.identifier_only and not node.lifecycle
    }

    source_groups: list[list[str]] = []
    group_by_source: dict[str, list[str]] = {}
    pair_partner_by_osm_key: dict[str, str] = {}
    osm_pairs: list[tuple[str, str]] = []
    for row in records["groups"]:
        if row["side"] == "source":
            members = list(row["members"])
            source_groups.append(members)
            for member in members:
                group_by_source[member] = members
        elif row["side"] == "osm" and row.get("stop_kind") == "pair":
            keys = [osm_by_id[m["node_id"]] for m in row["members"] if m["node_id"] in osm_by_id]
            if len(keys) == 2:
                a, b = keys
                pair_partner_by_osm_key[a] = b
                pair_partner_by_osm_key[b] = a
                osm_pairs.append((a, b))

    links_by_source: dict[str, set[str]] = defaultdict(set)
    links_by_osm: dict[str, set[str]] = defaultdict(set)
    for row in records["matches"]:
        if row["osm_key"] not in eligible_osm_keys:
            continue
        links_by_source[row["source_key"]].add(row["osm_key"])
        links_by_osm[row["osm_key"]].add(row["source_key"])

    unmatched_sources = {row["key"] for row in records["unmatched"] if row["side"] == "source"}
    unmatched_osm = {row["key"] for row in records["unmatched"] if row["side"] == "osm"}

    # Recompute Stage 1 accepted identifier readings on matching-eligible OSM elements.
    indexes = [(rule, IdentifierIndex(rule, source_stops.values())) for rule in profile.identifier_rules]
    accepted_osm_by_source: dict[str, set[str]] = defaultdict(set)
    for osm_key in eligible_osm_keys:
        node = osm_by_key[osm_key]
        if node.is_station:
            continue
        for _, index in indexes:
            reading = index.read(node, profile.long_distance)
            if not reading or not reading.stops:
                continue
            partner_key = pair_partner_by_osm_key.get(osm_key)
            for stop, _, _ in reading.stops:
                accepted_osm_by_source[stop.key].add(osm_key)
                if partner_key is not None:
                    accepted_osm_by_source[stop.key].add(partner_key)

    # Invariants 1, 2, 3: Source duplicate groups.
    for members in source_groups:
        tagged = [key for key in members if accepted_osm_by_source.get(key)]
        leader = tagged[0] if tagged else members[0]
        leader_links = links_by_source.get(leader, set())

        for key in tagged:
            expected = accepted_osm_by_source[key]
            actual = links_by_source.get(key, set())
            if actual != expected:
                violations.append(
                    f"Tagged member {key} links {sorted(actual)} != expected {sorted(expected)}"
                )

        for key in members:
            if key == leader or key in tagged:
                continue
            actual = links_by_source.get(key, set())
            if actual != leader_links:
                violations.append(
                    f"Follower {key} (leader {leader}) links {sorted(actual)} != leader links {sorted(leader_links)}"
                )
            leader_unmatched = leader in unmatched_sources and not leader_links
            follower_unmatched = key in unmatched_sources and not actual
            if follower_unmatched != leader_unmatched:
                violations.append(
                    f"Follower {key} unmatched={follower_unmatched} != leader {leader} unmatched={leader_unmatched}"
                )

    # Invariant 4: Strict OSM pair consistency invariant (zero exceptions).
    for a, b in osm_pairs:
        if links_by_osm.get(a, set()) != links_by_osm.get(b, set()):
            violations.append(
                f"OSM pair ({a}, {b}) links disagree: {sorted(links_by_osm.get(a, set()))} vs {sorted(links_by_osm.get(b, set()))}"
            )
        if (a in unmatched_osm) != (b in unmatched_osm):
            violations.append(
                f"OSM pair ({a}, {b}) unmatched status disagrees: {a in unmatched_osm} vs {b in unmatched_osm}"
            )

    return violations


def check_duplicate_problem_invariants(records: dict[str, list[dict]]) -> list[str]:
    """Check Change 3 problem invariants on bundle rows."""
    violations: list[str] = []

    osm_by_key = {row["key"]: row for row in records["osm_nodes"]}
    eligible_osm_ids = {
        row["node_id"] for row in records["osm_nodes"]
        if not row.get("identifier_only") and not row.get("lifecycle")
    }
    group_by_source: dict[str, list[str]] = {}
    source_groups: list[list[str]] = []
    for row in records["groups"]:
        if row["side"] == "source":
            members = list(row["members"])
            source_groups.append(members)
            for member in members:
                group_by_source[member] = members

    follower_pairs = {
        (row["source_key"], osm_by_key[row["osm_key"]]["node_id"])
        for row in records["matches"]
        if row["method"] == "source_duplicate_propagation" and row["osm_key"] in osm_by_key
    }
    unmatched_sources = {row["key"] for row in records["unmatched"] if row["side"] == "source"}

    source_dup_counts: dict[str, int] = defaultdict(int)
    unmatched_problem_sources: set[str] = set()
    for prob in records["problems"]:
        ptype = prob["problem_type"]
        skeys = prob.get("source_keys", [])
        oids = prob.get("osm_ids", [])
        if ptype == "duplicates" and prob.get("evidence", {}).get("has_source_duplicate"):
            for key in skeys:
                source_dup_counts[key] += 1
        if ptype == "unmatched":
            unmatched_problem_sources.update(skeys)
        if skeys and oids and ptype != "duplicates":
            for key in skeys:
                for oid in oids:
                    if (key, oid) in follower_pairs and oid in eligible_osm_ids:
                        violations.append(
                            f"Follower link ({key}, {oid}) carries non-duplicate problem {ptype}"
                        )

    for members in source_groups:
        for key in members:
            if source_dup_counts.get(key, 0) != 1:
                violations.append(
                    f"Source duplicate member {key} has {source_dup_counts.get(key, 0)} source duplicate problems (expected 1)"
                )
        if all(key in unmatched_sources for key in members):
            unmatched_in_group = [key for key in members if key in unmatched_problem_sources]
            if unmatched_in_group != [members[0]]:
                violations.append(
                    f"Unmatched group {members} has unmatched problems on {unmatched_in_group} (expected [{members[0]}])"
                )

    return violations
