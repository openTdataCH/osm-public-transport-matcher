"""
ProblemContext — precomputed shared state for all problem predicates.

Built once from pipeline output, then passed to every predicate so that
expensive operations (KDTree construction, UIC counting) happen only once.
"""

from __future__ import annotations

import math
import logging
from dataclasses import dataclass, field
from typing import Optional

from typing import TYPE_CHECKING

from scipy.spatial import KDTree
from osm_public_transport_matcher.core.identifiers import IdentifierIndex
from osm_public_transport_matcher.core.profile import MatchingProfile
from osm_public_transport_matcher.core.route_state import RouteState

from osm_public_transport_matcher.core.utils.common import haversine_distance
from osm_public_transport_matcher.core.utils.spatial_index import to_xyz, batch_to_xyz

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from osm_public_transport_matcher.core.models import MatchingOutput, MatchRecord, SourceStop, OsmNode

# ---------------------------------------------------------------------------
# Configuration constants
# ---------------------------------------------------------------------------



def _safe(val):
    """Return None for NaN / Inf / pandas-NA, else the value itself."""
    if val is None:
        return None
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    # Handle numpy/pandas NA types without importing pandas on every call
    try:
        if val != val:  # NaN != NaN is True
            return None
    except (TypeError, ValueError):
        pass
    return val


def _is_platform_like(pt: Optional[str]) -> bool:
    return pt in ('platform', 'stop_position')


# ---------------------------------------------------------------------------
# ProblemContext
# ---------------------------------------------------------------------------

@dataclass
class ProblemContext:
    """Precomputed indexes shared across all problem predicates."""

    profile: MatchingProfile = field(default_factory=MatchingProfile)
    route_state: RouteState = field(default_factory=RouteState)

    # Spatial indexes for unmatched priority computation
    osm_kdtree: Optional[KDTree] = None
    osm_points: list = field(default_factory=list)
    source_kdtree: Optional[KDTree] = None
    source_points: list = field(default_factory=list)

    # UIC population counts (for unmatched priority)
    source_count_by_uic: dict = field(default_factory=dict)
    osm_count_by_uic: dict = field(default_factory=dict)
    osm_platform_count_by_uic: dict = field(default_factory=dict)
    # Unmatched source stops per station reference (for disused elements)
    unmatched_source_by_station_ref: dict[str, list] = field(default_factory=dict)

    # Route evidence lookups for matched-pair diagnostics
    source_route_evidence_by_key: dict[str, dict[str, list]] = field(default_factory=dict)
    osm_node_routes: dict[str, list[dict]] = field(default_factory=dict)
    osm_name_dirs: dict[str, set[str]] = field(default_factory=dict)

    # Duplicate maps
    duplicate_key_map: dict = field(default_factory=dict)       # {key: [group]}
    duplicate_osm_group_map: dict = field(default_factory=dict)   # {node_id: [group]}
    duplicate_osm_node_ids: set = field(default_factory=set)      # set of node_ids
    # The one match that reports each matched duplicate stop
    duplicate_report_by_osm: dict = field(default_factory=dict)     # {node_id: MatchRecord}
    duplicate_report_by_source: dict = field(default_factory=dict)  # {key: MatchRecord}
    # Per-member duplicate-group metadata and leader -> follower mapping
    source_group_spread_m: dict[str, float] = field(default_factory=dict)
    source_group_followers_by_leader: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, output: 'MatchingOutput', profile: Optional[MatchingProfile] = None) -> "ProblemContext":
        """One-time construction of every shared index from pipeline output."""
        ctx = cls(
            profile=profile or MatchingProfile(),
            duplicate_key_map=output.duplicate_key_map,
            source_route_evidence_by_key=getattr(output, 'source_route_evidence_by_key', {}) or {},
            osm_node_routes=getattr(output, 'osm_node_routes', {}) or {},
            osm_name_dirs=getattr(output, 'osm_name_dirs', {}) or {},
        )

        matched = output.matched
        unmatched_source = output.unmatched_source
        unmatched_osm = output.unmatched_osm

        # -- Spatial indexes --------------------------------------------------
        ctx._build_spatial_indexes(matched, unmatched_source, unmatched_osm)

        # -- UIC counts -------------------------------------------------------
        ctx._build_uic_counts(matched, unmatched_source, unmatched_osm)

        # -- Build set of OSM node IDs that are members of pre-grouped stop units --
        grouped_osm_node_ids: set[str] = set()
        for stop_unit in getattr(output, 'osm_stop_units', []):
            if getattr(stop_unit, 'stop_kind', 'single') == 'single':
                continue
            for member in getattr(stop_unit, 'members', []):
                grouped_osm_node_ids.add(str(member.node_id))

        # -- OSM duplicate groups (excludes pre-grouped nodes and distinct explicit IDs) --
        all_source_nodes = getattr(output, 'all_source_nodes', ()) or ()
        ctx._build_osm_duplicate_map(matched, unmatched_osm, grouped_osm_node_ids, all_source_nodes)

        # -- Source duplicate group spread and leader -> followers ------------
        ctx._build_source_group_metadata(matched, unmatched_source, all_source_nodes)

        # -- The match that reports each matched duplicate stop ---------------
        ctx._build_duplicate_reports(matched)

        return ctx

    # ------------------------------------------------------------------
    # Public helpers used by predicates
    # ------------------------------------------------------------------

    def get_covered_route_evidence(self, source_key: str) -> dict[str, list]:
        """GTFS route evidence of ``source_key`` combined with any followers that copied its links."""
        followers = self.source_group_followers_by_leader.get(source_key)
        if not followers:
            return self.source_route_evidence_by_key.get(source_key, {'gtfs': []})
        combined = []
        seen = set()
        for key in (source_key, *followers):
            for item in self.source_route_evidence_by_key.get(key, {}).get('gtfs', ()):
                identity = (item.get('route_id'), item.get('direction_id'), item.get('direction_name'))
                if identity not in seen:
                    seen.add(identity)
                    combined.append(item)
        return {'gtfs': combined}

    def nearest_osm_distance(self, lat: float, lon: float) -> Optional[float]:
        """Great-circle distance (m) to the closest OSM point, or None."""
        return self._nearest_distance(self.osm_kdtree, self.osm_points, lat, lon)

    def nearest_source_distance(self, lat: float, lon: float) -> Optional[float]:
        """Great-circle distance (m) to the closest source point, or None."""
        return self._nearest_distance(self.source_kdtree, self.source_points, lat, lon)

    # ------------------------------------------------------------------
    # Private builders
    # ------------------------------------------------------------------

    def _build_spatial_indexes(self, matched: list['MatchRecord'], unmatched_source: list['SourceStop'], unmatched_osm: list['OsmNode']):
        # OSM point cloud (matched osm + unmatched osm)
        osm_coords = []
        for rec in matched:
            osm_coords.append((rec.osm_node.lat, rec.osm_node.lon))
        for node in unmatched_osm:
            osm_coords.append((node.lat, node.lon))

        if osm_coords:
            self.osm_points = batch_to_xyz(osm_coords).tolist()
            self.osm_kdtree = KDTree(self.osm_points)

        # source point cloud (matched source + unmatched source)
        source_coords = []
        for rec in matched:
            source_coords.append((rec.source_node.lat, rec.source_node.lon))
        for node in unmatched_source:
            source_coords.append((node.lat, node.lon))

        if source_coords:
            self.source_points = batch_to_xyz(source_coords).tolist()
            self.source_kdtree = KDTree(self.source_points)

    def _build_uic_counts(self, matched: list['MatchRecord'], unmatched_source: list['SourceStop'], unmatched_osm: list['OsmNode']):
        # Count each source duplicate group once, and each unique OSM element once.
        seen_source_units: set[str] = set()
        for rec in matched:
            node = rec.source_node
            unit = self.duplicate_key_map.get(str(node.key), [str(node.key)])[0]
            if node.station_ref and unit not in seen_source_units:
                seen_source_units.add(unit)
                key = str(node.station_ref)
                self.source_count_by_uic[key] = self.source_count_by_uic.get(key, 0) + 1
        for node in unmatched_source:
            if node.station_ref:
                key = str(node.station_ref)
                self.unmatched_source_by_station_ref.setdefault(key, []).append(node)
                unit = self.duplicate_key_map.get(str(node.key), [str(node.key)])[0]
                if unit not in seen_source_units:
                    seen_source_units.add(unit)
                    self.source_count_by_uic[key] = self.source_count_by_uic.get(key, 0) + 1

        seen_osm_ids: set[str] = set()
        for node in [*(rec.osm_node for rec in matched), *unmatched_osm]:
            node_id = str(node.node_id)
            if node_id in seen_osm_ids or not node.station_ref:
                continue
            seen_osm_ids.add(node_id)
            key = str(node.station_ref)
            self.osm_count_by_uic[key] = self.osm_count_by_uic.get(key, 0) + 1
            if node.is_station is False and _is_platform_like(node.public_transport):
                self.osm_platform_count_by_uic[key] = self.osm_platform_count_by_uic.get(key, 0) + 1

    def _build_source_group_metadata(self, matched: list['MatchRecord'], unmatched_source: list['SourceStop'],
                                     all_source_nodes) -> None:
        source_by_key = {str(node.key): node for node in all_source_nodes}
        for rec in matched:
            source_by_key.setdefault(str(rec.source_node.key), rec.source_node)
        for node in unmatched_source:
            source_by_key.setdefault(str(node.key), node)

        seen_groups: set[tuple[str, ...]] = set()
        for members in self.duplicate_key_map.values():
            identity = tuple(members)
            if identity in seen_groups:
                continue
            seen_groups.add(identity)
            nodes = [source_by_key[key] for key in members if key in source_by_key]
            spread = 0.0
            for i, left in enumerate(nodes):
                for right in nodes[i + 1:]:
                    dist = haversine_distance(left.lat, left.lon, right.lat, right.lon)
                    if dist is not None and dist > spread:
                        spread = dist
            spread = round(spread, 2)
            for key in members:
                self.source_group_spread_m[key] = spread

        followers_by_leader: dict[str, set[str]] = {}
        for rec in matched:
            if rec.match_type == 'source_duplicate_propagation':
                leader = rec.evidence.get('representative_source_key')
                if leader:
                    followers_by_leader.setdefault(str(leader), set()).add(str(rec.source_node.key))
        self.source_group_followers_by_leader = {
            leader: sorted(followers) for leader, followers in followers_by_leader.items()
        }

    def _explicit_osm_identifiers(self, nodes: dict[str, 'OsmNode'], all_source_nodes) -> dict[str, frozenset[str]]:
        if not self.profile.identifier_rules:
            return {}
        indexes = [IdentifierIndex(rule, all_source_nodes) for rule in self.profile.identifier_rules]
        ids_by_node: dict[str, frozenset[str]] = {}
        for node_id, node in nodes.items():
            if node.is_station:
                continue
            keys = set()
            for index in indexes:
                reading = index.read(node, self.profile.long_distance)
                if reading is None:
                    continue
                for stop, _, _ in (*reading.stops, *reading.far):
                    keys.add(stop.key)
                for value in reading.unknown:
                    keys.add(f'{index.rule.namespace}:{value}')
            if keys:
                ids_by_node[node_id] = frozenset(keys)
        return ids_by_node

    def _build_osm_duplicate_map(self, matched: list['MatchRecord'], unmatched_osm: list['OsmNode'],
                                 grouped_osm_node_ids: set[str] | None = None,
                                 all_source_nodes=()):
        """Build OSM duplicate groups by (uic_ref, local_ref) for platform-like nodes.

        Excludes node IDs that are members of pre-grouped OSM pairs (platform ↔ stop_position)
        and splits nodes carrying distinct explicit stop identifiers (e.g. ref:sloid).
        """
        grouped_osm_node_ids = grouped_osm_node_ids or set()
        by_key: dict[tuple, set[str]] = {}
        osm_by_id: dict[str, 'OsmNode'] = {}

        def _add(node):
            node_id = str(node.node_id)
            osm_by_id[node_id] = node
            if not node.station_ref or not node.local_ref or not _is_platform_like(node.public_transport):
                return
            if node_id in grouped_osm_node_ids:
                return
            key = (str(node.station_ref).strip(), str(node.local_ref).strip().lower())
            by_key.setdefault(key, set()).add(node_id)

        for rec in matched:
            _add(rec.osm_node)
        for node in unmatched_osm:
            _add(node)

        ids_by_node = self._explicit_osm_identifiers(osm_by_id, all_source_nodes)

        for node_ids in by_key.values():
            if len(node_ids) < 2:
                continue
            distinct_explicit = {ids_by_node[nid] for nid in node_ids if nid in ids_by_node}
            if len(distinct_explicit) >= 2:
                buckets: dict[frozenset[str], set[str]] = {}
                for nid in node_ids:
                    buckets.setdefault(ids_by_node.get(nid, frozenset()), set()).add(nid)
                groups_to_add = [bucket for bucket in buckets.values() if len(bucket) >= 2]
            else:
                groups_to_add = [node_ids]
            for bucket in groups_to_add:
                self.duplicate_osm_node_ids.update(bucket)
                group = sorted(bucket)
                for nid in bucket:
                    self.duplicate_osm_group_map[nid] = group

    def _build_duplicate_reports(self, matched: list['MatchRecord']):
        """Choose the one match that reports each matched duplicate stop.

        Every matched source duplicate member (including followers) gets reported
        once on its closest match (preferring non-propagated matches when both exist).
        Each matched OSM duplicate element is reported once on its closest
        non-propagated match. If the same match is chosen by both, ``duplicates_problem``
        emits one P2 problem with both flags set.
        """
        def pick_best(reports, stop_id, rec):
            def order(r):
                return r.propagated, r.distance_m, str(r.osm_node.node_id), str(r.source_node.key)
            if stop_id not in reports or order(rec) < order(reports[stop_id]):
                reports[stop_id] = rec

        for rec in matched:
            node_id, key = str(rec.osm_node.node_id), str(rec.source_node.key)
            if node_id in self.duplicate_osm_node_ids and not rec.propagated:
                pick_best(self.duplicate_report_by_osm, node_id, rec)
            if key in self.duplicate_key_map:
                pick_best(self.duplicate_report_by_source, key, rec)

    # ------------------------------------------------------------------
    # Shared nearest-distance helper
    # ------------------------------------------------------------------

    @staticmethod
    def _nearest_distance(tree: Optional[KDTree], points: list,
                          lat: float, lon: float) -> Optional[float]:
        if tree is None or not points:
            return None
        try:
            xyz = to_xyz(lat, lon)
            dist, idx = tree.query(xyz, k=1)
            # Convert chord distance on unit sphere to great-circle meters
            cos_theta = max(-1.0, min(1.0, 1 - (dist * dist) / 2.0))
            return 6371000.0 * math.acos(cos_theta)
        except Exception:
            return None
