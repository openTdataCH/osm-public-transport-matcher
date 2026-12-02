"""
Distance-based matching predicates.

Three predicates, each progressively looser:

* **GroupDistancePredicate** – conflict-free bipartite matching within UIC / name groups
* **LocalRefDistancePredicate** – exact ``local_ref`` match within *max_distance*
* **NearestDistancePredicate** – only-candidate or ratio-test proximity match
"""
from collections import defaultdict
from collections.abc import Callable
import logging
from typing import NamedTuple
import numpy as np
from scipy.optimize import linear_sum_assignment

from osm_public_transport_matcher.core.pipeline import MatchingContext
from osm_public_transport_matcher.core.predicates import BasePredicate
from osm_public_transport_matcher.core.models import SourceStop, OsmNode

logger = logging.getLogger(__name__)

def _filter_current_candidates(ctx: MatchingContext, candidates: list[tuple[OsmNode, float]]) -> list[tuple[OsmNode, float]]:
    """Drop candidates whose representative has been consumed since the batch query ran."""
    return [
        (node, distance)
        for node, distance in candidates
        if not ctx.osm.is_used(node.node_id)
    ]


# ---------------------------------------------------------------------------
# Shared helper – conflict-free bipartite matching
# ---------------------------------------------------------------------------

def bipartite_match_max_cardinality(
    source_entries: list[SourceStop],
    osm_nodes: list[OsmNode],
    max_distance: float | None,
) -> list[tuple[int, int, float]]:
    """Compute a conflict-free maximum-cardinality assignment under an optional distance cap.

    Objective order:
    1) maximize number of valid Source->OSM matches (all pairs when ``max_distance`` is ``None``,
       else pairs with ``distance <= max_distance``)
    2) minimize total matched distance among those maximum-cardinality solutions

    Rows and columns are ordered by source key and OSM node id before solving,
    so exact total-distance ties settle the same way in any input order.
    """
    n = len(source_entries)
    m = len(osm_nodes)
    if n == 0 or m == 0:
        return []

    source_order = sorted(range(n), key=lambda i: source_entries[i].key)
    osm_order = sorted(range(m), key=lambda j: str(osm_nodes[j].node_id))

    a_coords = np.array([(source_entries[i].lat, source_entries[i].lon) for i in source_order], dtype=float)
    o_coords = np.array([(osm_nodes[j].lat, osm_nodes[j].lon) for j in osm_order], dtype=float)

    lat1 = np.radians(a_coords[:, 0])[:, np.newaxis]
    lon1 = np.radians(a_coords[:, 1])[:, np.newaxis]
    lat2 = np.radians(o_coords[:, 0])[np.newaxis, :]
    lon2 = np.radians(o_coords[:, 1])[np.newaxis, :]

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = np.sin(dlat / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2) ** 2
    c = 2 * np.arctan2(np.sqrt(a), np.sqrt(1.0 - a))
    dist_matrix = 6371000.0 * c

    if max_distance is None:
        row_ind, col_ind = linear_sum_assignment(dist_matrix)
        return [
            (source_order[int(ai)], osm_order[int(oi)], float(dist_matrix[ai, oi]))
            for ai, oi in zip(row_ind, col_ind)
        ]

    valid = dist_matrix <= max_distance
    if not np.any(valid):
        return []

    # Strong lexicographic objective: unmatched is always more expensive than
    # any possible matched-distance tradeoff for this group.
    unmatched_penalty = (n + 1) * max_distance + 1.0
    invalid_penalty = unmatched_penalty * 1000.0

    # Add one dummy column per source entry to allow explicit unmatched choices.
    cost = np.full((n, m + n), unmatched_penalty, dtype=float)
    real_cost = np.where(valid, dist_matrix, invalid_penalty)
    cost[:, :m] = real_cost

    row_ind, col_ind = linear_sum_assignment(cost)

    results: list[tuple[int, int, float]] = []
    for ai, oi in zip(row_ind, col_ind):
        if oi < m and valid[ai, oi]:
            results.append((source_order[int(ai)], osm_order[int(oi)], float(dist_matrix[ai, oi])))

    return results


# ---------------------------------------------------------------------------
# Predicate 1 – group distance
# ---------------------------------------------------------------------------

class GroupDistancePredicate(BasePredicate):
    """Conflict-free maximum-cardinality proximity matching within UIC / name groups."""

    def __init__(
        self,
        max_distance: float | None = None,
        match_type_suffix: str = 'group_distance',
        notes_label: str = 'Conflict-free max-cardinality group assignment',
        name: str = 'GroupDistancePredicate',
    ):
        super().__init__(name=name)
        self.max_distance = max_distance
        self.match_type_suffix = match_type_suffix
        self.notes_label = notes_label

    def run(self, ctx: MatchingContext) -> None:
        matched_here: set[str] = set()
        max_distance = self.max_distance if self.max_distance is not None else ctx.max_distance

        # --- Build OSM groupings ---
        osm_by: dict[str, dict[str, list[OsmNode]]] = {
            'uic_ref': ctx.osm.get_all_unmatched_grouped(ctx.profile.osm_station_ref_tag),
            'uic_name': ctx.osm.get_all_unmatched_grouped('uic_name'),
            'name': ctx.osm.get_all_unmatched_grouped('name'),
        }

        # --- Try each grouping key in priority order ---
        # Note: 'number' -> uic_ref, 'name' -> name.
        grouping_keys = [
            ('uic_ref', lambda n: n.station_ref if ctx.profile.allows_station_reference(n) else None),
            ('uic_name', lambda n: n.name),
            ('name', lambda n: n.name),
        ]

        if not ctx.profile.station_reference_matching:
            grouping_keys = [item for item in grouping_keys if item[0] != 'uic_ref']

        # Convert unmatched source entries to list
        remaining = [e for e in ctx.source.get_unmatched_records() if e.key not in matched_here]
        
        for osm_key, getter in grouping_keys:
            grouped_source = defaultdict(list)
            for rec in remaining:
                val = getter(rec)
                if val and val != "":
                    group_key = (rec.namespace, str(val)) if osm_key == 'uic_ref' else str(val)
                    grouped_source[group_key].append(rec)

            for group_key in sorted(grouped_source):
                source_entries = grouped_source[group_key]
                group_val_str = group_key[1] if osm_key == 'uic_ref' else group_key
                valid_source_entries = [e for e in source_entries if e.key not in matched_here]
                if not valid_source_entries:
                    continue

                avail = [n for n in osm_by[osm_key].get(group_val_str, [])
                         if not ctx.osm.is_used(n.node_id)]
                if osm_key == 'uic_ref':
                    avail = [node for node in avail if all(ctx.profile.station_references_compatible(stop, node) for stop in valid_source_entries)]
                pairs = bipartite_match_max_cardinality(valid_source_entries, avail, max_distance)
                if not pairs:
                    continue

                for ai, oi, dist in pairs:
                    entry = valid_source_entries[ai]
                    osm = avail[oi]
                    ctx.commit(
                        source_node=entry,
                        osm_node=osm,
                        match_type=f'{osm_key}_{self.match_type_suffix}',
                        distance_m=dist,
                        notes=f"{self.notes_label} ({osm_key})",
                    )
                    matched_here.add(entry.key)

            # update remaining logic
            remaining = [e for e in remaining if e.key not in matched_here]


# ---------------------------------------------------------------------------
# Shared helper – batch radius query with uncontested per-stop proposals
# ---------------------------------------------------------------------------

class _RadiusProposal(NamedTuple):
    osm_node: OsmNode
    match_type: str
    distance_m: float
    notes: str


def _run_radius_proposals(
    ctx: MatchingContext,
    propose: Callable[[SourceStop, list[tuple[OsmNode, float]]], _RadiusProposal | None],
) -> None:
    """Batch-query OSM candidates within ``max_distance`` and commit uncontested proposals."""
    unmatched = ctx.source.get_unmatched_records()
    if not unmatched:
        return

    coords = [(e.lat, e.lon) for e in unmatched]
    batch_candidates = ctx.osm.batch_query_radius(coords, ctx.max_distance)
    proposals: dict[str, list[tuple[SourceStop, _RadiusProposal]]] = defaultdict(list)

    for entry, raw_candidates in zip(unmatched, batch_candidates):
        candidates = _filter_current_candidates(ctx, raw_candidates)
        if not candidates:
            continue
        proposal = propose(entry, candidates)
        if proposal is not None:
            proposals[proposal.osm_node.node_id].append((entry, proposal))

    for osm_id in sorted(proposals):
        if len(proposals[osm_id]) != 1:
            continue
        entry, proposal = proposals[osm_id][0]
        ctx.commit(
            source_node=entry,
            osm_node=proposal.osm_node,
            match_type=proposal.match_type,
            distance_m=proposal.distance_m,
            notes=proposal.notes,
        )


# ---------------------------------------------------------------------------
# Predicate 2 – local_ref within distance
# ---------------------------------------------------------------------------

class LocalRefDistancePredicate(BasePredicate):
    """Match by exact ``local_ref`` == source ``platform_code`` within *max_distance*."""

    def _propose(
        self,
        entry: SourceStop,
        candidates: list[tuple[OsmNode, float]],
    ) -> _RadiusProposal | None:
        desig = (entry.platform_code or '').strip()
        if not desig:
            return None

        matching = [
            (node, d) for node, d in candidates
            if (node.local_ref or '').strip().lower() == desig.lower()
        ]
        if not matching:
            return None

        best_dist = min(d for _, d in matching)
        best_nodes = [(node, d) for node, d in matching if d == best_dist]
        if len(best_nodes) != 1:
            return None

        best_node, best_dist = best_nodes[0]
        return _RadiusProposal(
            osm_node=best_node,
            match_type='local_ref_distance',
            distance_m=best_dist,
            notes="Exact local_ref match within max_distance",
        )

    def run(self, ctx: MatchingContext) -> None:
        _run_radius_proposals(ctx, self._propose)


# ---------------------------------------------------------------------------
# Predicate 3 – nearest candidate / ratio test
# ---------------------------------------------------------------------------

class NearestDistancePredicate(BasePredicate):
    """Only-candidate or ratio-test nearest matching within *max_distance*."""

    def __init__(self, mode: str = 'single', pass_label: str = 'first'):
        if mode not in {'single', 'ratio'}:
            raise ValueError("NearestDistancePredicate mode must be 'single' or 'ratio'")
        if pass_label not in {'first', 'second'}:
            raise ValueError("NearestDistancePredicate pass_label must be 'first' or 'second'")

        super().__init__(name=f'NearestDistancePredicate[{mode}:{pass_label}]')
        self.mode = mode
        self.pass_label = pass_label

    def _propose(
        self,
        ctx: MatchingContext,
        entry: SourceStop,
        candidates: list[tuple[OsmNode, float]],
    ) -> _RadiusProposal | None:
        # Filter out candidates whose local_ref contradicts source platform_code
        desig = (entry.platform_code or '').strip().lower()
        if desig:
            candidates = [
                (node, d) for node, d in candidates
                if not (node.local_ref or '').strip() or (node.local_ref or '').strip().lower() == desig
            ]
            if not candidates:
                return None

        candidates.sort(key=lambda x: (x[1], x[0].node_id))

        # Case A: only candidate
        if self.mode == 'single' and len(candidates) == 1:
            node, d = candidates[0]
            match_type = 'distance_only_candidate'
            notes = 'Only candidate within max_distance'
            if self.pass_label == 'second':
                match_type = 'distance_only_candidate_second_pass'
                notes = 'Only candidate within max_distance (second pass)'
            return _RadiusProposal(node, match_type, d, notes)

        # Case B: ratio test
        if self.mode == 'ratio' and len(candidates) > 1:
            d1 = candidates[0][1]
            d2 = candidates[1][1]
            if d2 >= ctx.profile.ratio_min_second_distance and (d1 == 0 or d2 / d1 >= ctx.profile.ratio_factor):
                node = candidates[0][0]
                notes = f"Ratio test: d1={d1:.1f}m, d2={d2:.1f}m, ratio={(d2 / d1 if d1 else float('inf')):.1f}"
                return _RadiusProposal(node, 'distance_ratio', d1, notes)

        return None

    def run(self, ctx: MatchingContext) -> None:
        _run_radius_proposals(ctx, lambda entry, candidates: self._propose(ctx, entry, candidates))
