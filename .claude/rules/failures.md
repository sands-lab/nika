---
paths:
  - "src/nika/failures/**"
  - "src/nika/platforms/fault_ops.py"
  - "src/nika/platforms/fault_ops_facets.py"
  - "src/nika/runtime/shared/host_tc.py"
  - "src/nika/validation/symptom/**"
  - "src/nika/probes/**"
  - "specs/failure-sources.json"
  - "scripts/failure_sources.py"
---

Failure rules are in `specs/fault-lifecycle.md` (rule IDs `FAULT-*`). Per-failure facts live in `specs/failure-sources.json`; `specs/failure-reference.md` defines the fields, and `uv run python scripts/failure_sources.py --write-docs` regenerates `specs/generated/failures/`. Read it before changing these paths.

Check the boundary with `uv run pytest -q tests/documentation/test_failure_sources.py tests/nika/failures/test_resource_mapping.py tests/nika/failures/test_recovery_lifecycle.py`.
