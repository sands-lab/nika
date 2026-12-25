---
paths:
  - "src/nika/net_env/**"
  - "src/nika/validation/**"
  - "src/nika/execution/env_start.py"
  - "src/nika/net_env/*/verify.py"
  - "src/nika/net_env/isp/**"
  - "src/nika/net_env/frr_validation.py"
  - "src/nika/workflows/validation/**"
  - "src/nika/net_env/routing_checks.py"
  - "src/nika/net_env/srl_validation.py"
  - "src/nika/net_env/isp/validation/**"
---

Scenario rules are in `specs/scenario-validation.md`, per-scenario runtime checks in `specs/scenario-readiness.md`, and synthesis and formal verification in `specs/scenario-verification.md`. Read it before changing these paths.

Check the boundary with `uv run pytest -q tests/nika/net_env/test_validation_contract.py tests/nika/net_env/test_scenario_discovery.py`.
