---
paths:
  - "src/nika/**"
  - "src/agent/**"
  - "sdk/python/**"
  - "pyrightconfig.json"
---

Package layers, import boundaries and the public API are defined in `specs/architecture.md` (rule IDs `ARCH-*`). Read it before changing these paths.

Check the boundary with `uv run pytest -q tests/ci/test_authoring_boundaries.py`.
