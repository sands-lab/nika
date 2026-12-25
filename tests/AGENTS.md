# Tests

The [test contracts](../specs/testing.md) define tiers, CI gates and CI path selection. The [testing guide](../docs/development/testing.md) explains how to run each suite.

## Rules

* Give every test exactly one tier marker: `unit`, `contract`, `integration` or `e2e`. Add `live`, `sandbox`, `ci_smoke` or `nightly` only as an extra requirement marker. Gate: `pytest_collection_modifyitems` in `tests/conftest.py`.
* Choose the narrowest tier that can observe the guarantee. Unit tests cover parsing, schemas, deterministic transformations, compatibility rules and pure algorithms.
* Before you add a test file, search for existing coverage of the same setup and guarantee. Extend that test instead.
* Never add `skip`, `skipif` or `xfail` to make a change pass. Never loosen an assertion, delete a test, or edit a fixture or digest for that reason. If a test looks wrong, stop and report the conflict.
* Decide Docker availability at setup through the shared `docker_daemon` fixture, never in a collection-time skip marker.
* Published engine fixtures under `tests/fixtures/benchmark/engines/` are verbatim copies pinned by SHA-256. Never regenerate them to fix a test.
* Test observable behavior through the caller's path, with expectations that do not come from the implementation under test.
* Keep a small durable regression set for user-visible behavior, important failure modes, benchmark contracts and reusable core logic. Remove temporary tests and helpers when the feature is done.
* Keep environment differences in declared specifications and deployment parameters, and share one set of acceptance assertions across them.

## Tests that create resources

* An `integration` or `e2e` test must release every resource it creates, including on failure, and nothing else.
* Close sessions with `nika session close --session_id <id>` or the matching fixture, not with manual Docker, Kathará or Containerlab commands.
* Check observable network state, not only the return value of an injection. Observable state includes routes, protocol sessions, counters, traffic, telemetry, symptoms and recovery.
* A passing test is incomplete when it leaves resources behind. It is also incomplete when it skips the runtime path it claims to cover.

## Run the checks

```shell
uv run pytest -q -m "unit or contract" tests/<area>
uv run pytest -q -m contract tests/ci/test_authoring_boundaries.py
```
