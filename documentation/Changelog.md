# Matching engine changelog

Here you can find notable changes to the standalone `osm-public-transport-matcher` package, its adapters, matching behaviour, result production and command-line interface.

---

## Version 0.3.1

- **Two-sided stop SLOID handling** — Ignore platform-level SLOIDs on two-sided stop middle nodes (preventing unmatched-ID errors) and conflicting side SLOIDs, reporting them as P3 and P2 identifier problems. See [E2.1](2.1%20Reference%20matching.md) and [E4.1](4.1%20Stop%20problems.md).
- **Faster OSM node lookups** — Replaced linear scans in `OsmState.get_by_node_id` with O(1) dict lookups.

## Version 0.3.0

- **Permutation-invariant stop matching** — Matching no longer depends on input order across pre-grouping, reference, name and distance rules, with deterministic tie-breaking and uncontested-choice commits. See [E2](2.%20Matching%20process.md), [E2.1](2.1%20Reference%20matching.md), [E2.2](2.2%20Name%20matching.md) and [E2.4](2.4%20Distance%20matching.md).
- **ATLAS duplicate group matching invariant and GTFS representative** — Source duplicate groups now prefer GTFS-active members as their representative, combine GTFS lines across group members in the GTFS route rule, and expand followers once at the end of `run_pipeline()` so tagged members follow their tags and untagged followers receive every link of the group leader (ensuring symmetric links across OSM pairs and multi-element station matches). Problem detection reports match problems only on non-follower links, emits one `unmatched` problem per unmatched group, gives every group member a `duplicates` problem (merging OSM duplicates on the same match at P2 with `group_spread_m` and `representative_source_key` in evidence), counts duplicate groups once in station counts, and skips OSM duplicate flagging across elements with distinct explicit stop identifiers. See [E1.1](1.1%20Swiss%20ATLAS%20stops.md), [E2](2.%20Matching%20process.md), [E4.1](4.1%20Stop%20problems.md) and [E6](6.%20Engine%20tests.md).
- **Strict OSM pair consistency invariant** — OSM grouping no longer pairs OSM elements with different explicit stop identifiers or pairs a multi-platform-tagged element with an untagged partner, and `osm_pair_propagation` runs once at the end of `run_pipeline()` (`_expand_osm_pairs()`) so both members of every PTv2 pair always end up with the exact same matched stops with zero exceptions. See [E2](2.%20Matching%20process.md) and [E2.1](2.1%20Reference%20matching.md).
- **ATLAS duplicate grouping by operator** — ATLAS source duplicate detection now includes the operator in its grouping key. See [E1.1](1.1%20Swiss%20ATLAS%20stops.md).
- **Property-based matching tests** — Strengthened Hypothesis property tests on stop matching and the distance allocator, including permutation invariance. See [E6](6.%20Engine%20tests.md).
- **Swiss example GTFS feed** — Added a minimal GTFS feed in `examples/swiss/gtfs/` for route-matching examples and integration tests.
- **Module catalog in `modules.json`** — Migrated `quality/modules.yml` to `quality/modules.json` and removed retired catalog fields.

## Version 0.2.0

- **Swiss Overpass default** — `refresh_swiss()` tries `https://overpass.osm.ch/api/interpreter` first and falls back to `https://overpass-api.de/api/interpreter` when `OVERPASS_API_URL` is not set; generic `acquisition/overpass.py` calls keep `https://overpass-api.de/api/interpreter` as their default. See [E1.3](1.3%20OSM%20input%20and%20acquisition.md#the-download).
- **Validate `osm_base` timestamps** — `osm_base_time()` returns `None` when an Overpass server reports a non-timestamp `osm_base` (such as a replication sequence number), so consumers fall back to `last_overpass_query_at` instead of showing a raw number.

## Version 0.1.1

- **`GTFS_MEMORY_LIMIT` defaults to `1536MB`** — `768MB` ran out of memory on the Swiss feed. See [E5.2](5.2%20Pipeline%20performance.md#settings-and-logs).

## Version 0.1.0

First public release. The matching code of the atlas.osm.ch review application becomes a package of its own, which the application now consumes through result bundles.

### Matching

- **Source-neutral core** — Stop matching, problem detection, route comparison and quality metrics run on normalized records, without file, network or database access. A `MatchingProfile` holds the rule order and thresholds; `profiles.SWITZERLAND` is the Swiss policy, and the generic default needs no SLOID or UIC identifiers.
- **Stop matching rules** — Identifier, reference, name, GTFS route and distance rules, in that order. Each match names the rule and branch that decided it, such as `sloid_identifier` or `gtfs_shared_route`. See [E2](2.%20Matching%20process.md#the-matching-rules).
- **Route comparison** — `compare_routes()` compares the itineraries of every source line and OSM PTv2 line that could be the same line, named by a route ID or sharing mode and line number, and links those whose stops agree; a source line whose stops agree with no OSM line is linked by its route ID alone when the two share a stop. A line can be linked to several lines of the other side: the timetable splits one line into several routes, and OSM can hold a line twice. The itineraries of each link are then paired stop by stop, counting another platform of the same station as the same stop. A relation without `ref_trips` has no direction and is paired on its stops in order; two different known directions are never paired. See [E3.2](3.2%20Route-route%20matching.md).
- **Problems** — Distance, unmatched, attribute, route contradiction, duplicate, disused and identifier problems, each with a priority from P1 to P3. A duplicate is reported once per stop, on its closest match that a rule made, never on a propagated match. See [E4.1](4.1%20Stop%20problems.md).

### Inputs

- **Adapters** — Generic GTFS (folder or ZIP), Swiss ATLAS with GTFS-to-SLOID resolution, and OSM XML, whose stop reader and route reader take their station ways from one shared rule. Other datasets return the public `AdapterResult`. See [E1](1.%20Input%20integrations%20%26%20acquisition.md).
- **Swiss acquisition** — Optional downloads of ATLAS, the Swiss GTFS feed, the Swiss boundary and an Overpass snapshot, with verified caches. Only public transport route relations are downloaded, and an invalid Overpass answer fails the run instead of being matched as a partial snapshot.

### Results and operations

- **Result bundle, schema 1** — A validated, checksummed and atomically published directory of stops, matches, unmatched entities, groups, problems, routes and diagnostics. See [Result bundle format](Result%20bundle%20format.md).
- **Command line** — `osm-public-transport-matcher swiss` and `osm-public-transport-matcher gtfs`, with structured progress events.
