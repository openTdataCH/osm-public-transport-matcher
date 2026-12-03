# Engine quality evidence

This directory defines responsibility ownership and quality checks for `osm-public-transport-matcher`. The engine verifies itself without the review application; the application combines both repositories' reports and runs consumer/PostGIS checks.

## Set up and run

Run from the engine checkout using Python 3.13 (matching CI; the package itself supports Python 3.10+), Git and `make`. Installing dependencies needs package-registry access; the tests run offline.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -e '.[swiss,gtfs,acquisition,test,quality]'
make quality-fast PYTHON=.venv/bin/python
make quality PYTHON=.venv/bin/python
```

Optional extras and tool settings live in [pyproject.toml](../pyproject.toml): `quality` installs pytest, pytest-cov, Ruff, Hypothesis, JSON Schema validation and Vulture; `test` covers focused core tests; `mutation` adds mutmut for the optional sample below.

| Command | What it verifies or produces |
|---|---|
| `make quality-fast` | Catalog schema, ownership, test references, static import boundaries, and Ruff `E9`/`F` rules across `src`, `tests` and `quality` |
| `make quality-test` | Full engine pytest suite, branch coverage JSON/XML and JUnit XML |
| `make quality` | Both commands above (the engine CI gate) |
| `make quality-mutation` | Bounded mutation sample on result validation and its report |

The [Makefile](../Makefile) defaults `PYTHON` to `python3.13` and `OUTPUT_DIR` to `quality/raw` (relative to the engine checkout). Pass an absolute `OUTPUT_DIR` when collecting reports from the sibling application checkout:

```sh
make -C ../engine quality-test \
  PYTHON="$PWD/../engine/.venv/bin/python" \
  OUTPUT_DIR="$PWD/quality/raw"
```

Standard analyser variables (`COVERAGE_FILE`, `RUFF_CACHE_DIR`) can relocate scratch files when the engine checkout is mounted read-only.

## Ownership and catalog changes

[modules.json](modules.json) is validated against [modules.schema.json](modules.schema.json) (shared with the application). Update it when responsibilities or dependencies change:

| Module | Responsibility |
|---|---|
| `engine.core-matching` | Normalised matching, allocation, route comparison, problem detection and progress/statistics support |
| `engine.integrations` | Acquisition, adapters, dataset profiles, composition and caches |
| `engine.result-producer` | Result validation/publication, public API and CLI, quality tooling, workflows and deployment configuration |

[check.py](check.py) discovers tracked and nonignored production files via Git (or a pruned filesystem scan without `.git`) independently of the ownership globs; every production file must have exactly one owner, and exclusions cover only nonproduction categories (fixtures, generated artifacts, bytecode).

When adding or moving files:

1. Update the owning module's `source` globs, associated `tests`, and `dependencies` in [modules.json](modules.json).
2. Run `make quality-fast`, then `make quality`.

The standalone check enforces schema, unique ownership and import boundaries; the application's combined check also enforces declared cross-module `dependencies`.

## Source boundaries and the public policy API

Source-neutral policy dataclasses live in [core/profile.py](../src/osm_public_transport_matcher/core/profile.py). `osm_public_transport_matcher.profiles` re-exports `GroupingPolicy`, `IdentifierRule`, `MatchingProfile` and `ReferenceRule` beside `SWITZERLAND`; `osm_public_transport_matcher` exports `IdentifierRule`, `MatchingProfile` and `ReferenceRule` without importing the dataset-profile package (verified in [test_architecture.py](../tests/test_architecture.py)).

The AST guard in [check.py](check.py) resolves absolute and relative static imports: `src/osm_public_transport_matcher/core` cannot import acquisition, adapters, profiles, results, `swiss.py` or `cli.py`, and no package file may import `backend` or `stop_sync_osm_atlas`. Dynamic imports and public-facade changes still require review.

## Tests, coverage, and artifacts

- [test_quality_properties.py](../tests/test_quality_properties.py) checks bundle round-trips with arbitrary Unicode IDs, single-classification/one-to-one matching and permutation invariance under both profiles, distance-allocator optimality against exhaustive search, and coordinate boundary validation (accepting ±90/±180, rejecting adjacent out-of-range floats).
- [test_results.py](../tests/test_results.py) covers corrupt bundles, incomplete outputs, atomic publication failure and concurrent writers.
- [test_architecture.py](../tests/test_architecture.py) covers import boundaries, public policy aliases and ownership discovery in Git checkouts and source archives.

| Generated path under `OUTPUT_DIR` | Evidence |
|---|---|
| `engine-python-coverage.json` | File-level statement and branch counts |
| `engine-python-coverage.xml` | Cobertura-compatible coverage |
| `engine-tests.xml` | JUnit test outcomes |
| `engine-mutation-provenance.json` | Mutation scope, revision and source/test SHA-256 digests |
| `engine-mutation.json`, `engine-mutation.txt` | Selected mutation outcomes and provenance |

Coverage measures all of `src/osm_public_transport_matcher` (including unimported modules) with no arbitrary engine-wide threshold; generated files, `.coverage`, caches and `mutants/` are excluded from Git and the Docker build context.

## Mutation scope, provenance, and surviving mutants

Mutation testing requires the `mutation` extra and process-fork support (CI runs it on Linux):

```sh
.venv/bin/python -m pip install -e '.[mutation]'
make quality-mutation PYTHON=.venv/bin/python
```

The default `MUTATION_TARGET` is `osm_public_transport_matcher.results.validation.*_position*` (the coordinate validator only). Mutmut mutates [results/validation.py](../src/osm_public_transport_matcher/results/validation.py) and runs [test_results.py](../tests/test_results.py) and [test_quality_properties.py](../tests/test_quality_properties.py). To test the full validator, pass `MUTATION_TARGET='osm_public_transport_matcher.results.validation.*'`.

[mutation_report.py](mutation_report.py) records the Git revision and target/test SHA-256 digests before running and fails if source, tests or scope change mid-run, or if no mutants match. The sample is advisory: surviving mutants do not fail the exit code, so inspect survivors directly and add behavioural tests where needed:

```sh
.venv/bin/python -m mutmut show <mutant-name>
.venv/bin/python -m mutmut browse
```

See the [mutmut reference](https://mutmut.readthedocs.io/en/latest/) for configuration details.

## Cross-repository verification and the application dashboard

From the sibling application checkout, `make quality` (reading `../engine` or `ENGINE_DIR`) runs both suites in separate interpreters plus consumer and PostGIS publication checks, writes `quality/raw/checks.json`, and aggregates both repos into `quality/evidence.json` via `python scripts/quality.py report`. See [A4.3 Code quality](https://github.com/openTdataCH/stop_sync_osm_atlas/blob/main/documentation/4.3%20Code%20quality.md) and [A4.4 Running the quality checks](https://github.com/openTdataCH/stop_sync_osm_atlas/blob/main/documentation/4.4%20Running%20the%20quality%20checks.md).

## CI, baselines, and remaining limits

- [tests.yml](../.github/workflows/tests.yml): runs `make quality` on pushes and PRs (Python 3.13), uploads `engine-quality-evidence` even on failure, and verifies the installed package from outside the checkout.
- [quality-periodic.yml](../.github/workflows/quality-periodic.yml): runs `make quality-mutation` on Mondays at 04:19 UTC and on manual dispatch (20-minute timeout), uploading `engine-mutation-sample`.
- [security.yml](../.github/workflows/security.yml): runs on PRs, Mondays at 04:27 UTC and manual dispatch. Runs Python CodeQL over `src`, and audits the resolved production extras (`acquisition`, `swiss`, `gtfs`) in an isolated venv with pinned `pip-audit`, failing on any reported vulnerability and uploading `engine-dependency-security-<sha>`.

The duplicated-block baseline (`quality/baseline.json`) lives in the application checkout and covers both repos; standalone engine checks enforce Ruff unused-code rules (`F401`, `F841`), while the combined runner checks jscpd clones and unreferenced functions. Refresh baselines only deliberately after reviewing findings.

Branch protection must be configured by repository administrators to require these workflows. Broad mutation coverage, static type checking, browser E2E checks and performance budgets are outside this suite.
