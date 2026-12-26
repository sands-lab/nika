---
paths:
  - "src/nika/engine_protocol.py"
  - "src/nika/benchmark_engine/**"
  - "src/nika/release/**"
  - "src/nika/workflows/benchmark/engine_lifecycle.py"
  - "benchmark/releases/**"
  - "src/nika/net_env/utils/kathara/docker_files/docker_images.py"
  - "src/nika/workflows/benchmark/**"
  - "src/nika/remote/**"
  - "src/nika/mcp/**"
  - "src/nika/agents/mcp_config.py"
  - "src/nika/evaluation/report_mapper.py"
  - "src/nika/utils/agent_session_id.py"
  - "src/nika/release/provenance.py"
  - "src/nika/workflows/benchmark/trial_record.py"
  - "src/nika/workflows/leaderboard/pack.py"
  - "src/nika/utils/trace_events.py"
  - "src/nika/evaluator/**"
  - "src/nika/agents/oracle/**"
  - "src/nika/workflows/benchmark/_oracle_worker.py"
  - "src/nika/failures/rca/models.py"
---

Release contracts start at `specs/benchmark-contracts.md`, which links the Contract A to D files and scoring under `specs/contracts/` (rule IDs `A-*`, `B-*`, `C-*`, `D-*`, `SCORE-*`). Read it before changing these paths.

Check the boundary with `uv run pytest -q tests/benchmark/test_release_tasks.py tests/benchmark/test_score_reply.py tests/benchmark/test_engine_fence.py`.
