---
paths:
  - "tests/**"
  - "pyproject.toml"
  - "pyrightconfig.json"
  - ".github/workflows/ci.yml"
---

Test tiers, CI gates and CI path planning are defined in `specs/testing.md`. Read it before changing these paths.

Check the boundary with `uv run pytest -q tests/ci/test_plan.py`.
