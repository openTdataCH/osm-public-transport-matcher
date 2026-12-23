"""Swiss ATLAS normalization, inactive-stop classification and duplicate policy."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

import pandas as pd

from osm_public_transport_matcher.core.models import Reference, SourceStop
from osm_public_transport_matcher.core.state import SourceState
from .route_products import scope_source_stop_keys, source_route_evidence

# Operator-specific operational number ranges used for virtual replacement quays
# (only applied when customer-facing designation is empty and the SLOID has no GTFS trips).
_REPLACEMENT_CODE_RANGES: dict[str, tuple[int, int]] = {
    'VBZ': (80, 99),
    'VBG': (80, 99),
    'VZO': (80, 99),
    'SZU Auto': (80, 99),
    'PAG': (80, 99),
    'FB': (80, 99),
    'BVB': (90, 99),
    'ZVB': (90, 99),
}


def _text(value) -> str:
    return '' if pd.isna(value) else str(value).strip()


def _resolved_station_refs(
    rows: list[dict],
    resolved_sloids: set[str] | None,
    gtfs_station_uics: set[str] | None = None,
) -> set[str]:
    """Station UICs present in GTFS, via any resolved platform SLOID or station stop."""
    if resolved_sloids is None:
        return set()
    uics = set(gtfs_station_uics or ())
    for row in rows:
        if _text(row.get('sloid')) in resolved_sloids:
            uic = _text(row.get('number'))
            if uic:
                uics.add(uic)
    return uics


def _inactive_reason_for_row(
    row: dict,
    *,
    resolved_sloids: set[str] | None = None,
    resolved_station_uics: set[str] | None = None,
    regular_route_uics: set[str] | None = None,
) -> str | None:
    """Return an inactive reason code for a Swiss ATLAS row, or None if active."""
    if _text(row.get('operatingPointTechnicalTimetableType')) == 'EX_STOP_POINT':
        return 'ex_stop_point'
    if _text(row.get('servicePointStatus')) in ('REVOKED', 'WITHDRAWN'):
        return 'revoked'
    if resolved_sloids is None:
        return None
    if _text(row.get('sloid')) in resolved_sloids:
        return None
    uic = _text(row.get('number'))
    stop_point_type = _text(row.get('stopPointType'))
    if stop_point_type == 'OUT_OF_ORDER' and not (
        uic and resolved_station_uics and uic in resolved_station_uics
    ):
        return 'out_of_order'
    if (
        _text(row.get('isReplacementServiceOrg')).lower() == 'true'
        and stop_point_type != 'ORDERLY'
        and (regular_route_uics is None or uic not in regular_route_uics)
    ):
        return 'replacement_org'
    if not _text(row.get('designation')):
        operator = (
            _text(row.get('servicePointBusinessOrganisationAbbreviationEn'))
            or _text(row.get('servicePointBusinessOrganisationAbbreviationDe'))
        )
        op_range = _REPLACEMENT_CODE_RANGES.get(operator)
        op_code = _text(row.get('designationOperational'))
        if op_range and op_code.isdigit() and op_range[0] <= int(op_code) <= op_range[1]:
            return 'replacement_code'
    return None


def regular_route_station_refs(route_data: dict | None) -> set[str]:
    """Station references served by at least one regular (non-EV) GTFS route."""
    if not route_data:
        return set()
    routes = route_data.get('source_routes')
    itineraries = route_data.get('source_itineraries')
    calls = route_data.get('source_stop_calls')
    if routes is None or itineraries is None or calls is None or routes.empty or itineraries.empty or calls.empty:
        return set()
    regular_routes = set()
    for row in routes.to_dict('records'):
        desc = _text(row.get('route_desc')).upper()
        short = _text(row.get('route_short_name')).upper()
        route_id = _text(row.get('route_id'))
        if route_id and desc != 'EV' and not short.startswith('EV'):
            regular_routes.add(route_id)
    regular_itineraries = {
        _text(row.get('itinerary_id'))
        for row in itineraries.to_dict('records')
        if _text(row.get('itinerary_id')) and _text(row.get('route_id')) in regular_routes
    }
    return {
        _text(row.get('station_ref'))
        for row in calls.to_dict('records')
        if _text(row.get('itinerary_id')) in regular_itineraries and _text(row.get('station_ref'))
    }


def apply_inactive_atlas(
    records: list[SourceStop],
    frame: pd.DataFrame,
    *,
    resolved_sloids: set[str] | None = None,
    gtfs_station_uics: set[str] | None = None,
    regular_route_uics: set[str] | None = None,
) -> list[SourceStop]:
    """Attach ``inactive_reason`` to Swiss ATLAS records using metadata and GTFS activity."""
    rows = frame.to_dict('records')
    resolved_station_uics = _resolved_station_refs(rows, resolved_sloids, gtfs_station_uics)
    reasons_by_sloid = {}
    for row in rows:
        sloid = _text(row.get('sloid'))
        if sloid:
            reason = _inactive_reason_for_row(
                row,
                resolved_sloids=resolved_sloids,
                resolved_station_uics=resolved_station_uics,
                regular_route_uics=regular_route_uics,
            )
            if reason:
                reasons_by_sloid[sloid] = reason
    if not reasons_by_sloid:
        return records
    return [
        replace(stop, inactive_reason=reasons_by_sloid[stop.source_id])
        if stop.source_id in reasons_by_sloid else stop
        for stop in records
    ]


def atlas_records(
    frame: pd.DataFrame,
    *,
    namespace: str = 'atlas',
    resolved_sloids: set[str] | None = None,
    gtfs_station_uics: set[str] | None = None,
    regular_route_uics: set[str] | None = None,
) -> list[SourceStop]:
    """Convert Swiss columns to generic source records, preserving native identity."""
    required = {'sloid', 'wgs84North', 'wgs84East'}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f'ATLAS input lacks required columns: {sorted(missing)}')
    rows = frame.to_dict('records')
    resolved_station_uics = _resolved_station_refs(rows, resolved_sloids, gtfs_station_uics)
    records = []
    for row in rows:
        source_id = _text(row.get('sloid'))
        if not source_id:
            raise ValueError('ATLAS input has an empty SLOID')
        uic = _text(row.get('number'))
        records.append(SourceStop(
            namespace=namespace, source_id=source_id,
            lat=float(row['wgs84North']), lon=float(row['wgs84East']),
            name=_text(row.get('designationOfficial')),
            platform_code=_text(row.get('designation')), station_ref=uic,
            operator=_text(row.get('servicePointBusinessOrganisationAbbreviationEn')),
            operator_id=_text(row.get('servicePointBusinessOrganisation')),
            operator_name=_text(row.get('servicePointBusinessOrganisationDescriptionEn')),
            references=tuple([Reference('sloid', source_id, 'stop')] + ([Reference('uic', uic, 'station')] if uic else [])),
            inactive_reason=_inactive_reason_for_row(
                row,
                resolved_sloids=resolved_sloids,
                resolved_station_uics=resolved_station_uics,
                regular_route_uics=regular_route_uics,
            ),
            extensions={'switzerland': {'sloid': source_id}},
        ))
    return records


def atlas_state(records: list[SourceStop], route_data: dict | None = None) -> SourceState:
    groups = defaultdict(list)
    for stop in records:
        if stop.inactive_reason:
            continue
        if stop.station_ref and stop.platform_code:
            operator = stop.operator_id or stop.operator
            groups[(stop.station_ref, stop.platform_code, operator)].append(stop.key)
    duplicate_keys = {}
    for group in groups.values():
        if len(group) > 1:
            members = sorted(group)
            duplicate_keys.update({key: members for key in members})
    normalized_routes = scope_source_stop_keys(route_data or {}, {stop.source_id: stop.key for stop in records})
    active_keys = {stop.key for stop in records if not stop.inactive_reason}
    evidence = {key: value for key, value in source_route_evidence(normalized_routes).items() if key in active_keys}
    return SourceState(records, duplicate_key_map=duplicate_keys, route_evidence_by_key=evidence)
