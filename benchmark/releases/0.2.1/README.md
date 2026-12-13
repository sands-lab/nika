# nika-bench 0.2.1

Patch release of benchmark revision `0.2`. Its Dev and Test task files, ground truth, and scoring are identical to [`0.2.0`](../0.2.0/README.md), so results from `0.2.0` and `0.2.1` stay comparable under benchmark revision `0.2`. Use `0.2.1` for new runs on revision `0.2`.

Machine loaders read [`RELEASE.yaml`](RELEASE.yaml). Task rows are in [`dev.yaml`](dev.yaml) and [`test.yaml`](test.yaml).

## Run

Prerequisites: a checkout of NIKA's `dev` branch (or `main` once it includes `0.2.1`) containing `benchmark/releases/0.2.1/RELEASE.yaml` ([Install NIKA](../../../docs/operations/installation.md#choose-main-or-dev)), working Docker, and a configured agent. On a shallow or single-branch clone, verify and fetch the pinned `engine.tag` commit first using the commands in [Benchmark configuration](../../../docs/benchmarks/benchmark-configuration.md#benchmark-release-nika-bench021). Then run:

```shell
uv run nika benchmark releases
uv run nika benchmark run --release 0.2.1 --split test --result_dir results/my-run
```

For reproducible runs, pass `--release 0.2.1`. Default split is `test` with `n_trials=3` (`85 × 3` trials; Dev has `84 × 3`). Official scoring uses rule-based RCA F1 (`leaderboard_primary: rca_f1`; `judge_allowed: false`).

## Engine update

With this engine, the current NIKA CLI can run benchmark revision `0.2` as a container service (engine API version 1) without changing tasks, agent-visible tools, or scoring:

- Keeps trial `run.json` ownership in the frontend and returns trial metadata through the engine protocol (`TrialHandle`).
- Runs engine-side fault-presence checks: `begin` logs `post_inject` and starts the `during_agent` timer, normal teardown (`stop_trial` when `status != "aborted"`) executes any pending `during_agent` check before `before_cleanup`, and an aborted trial cancels pending checks.
- Ships Docker's `buildx` plugin inside the engine image so `sdn_l3_clos` can build `nika/onos:0.2.0` without a prebuilt host copy.

See [Benchmark contracts](../../../docs/development/benchmark-contracts.md#b-lifecycle-protocol) for the `TrialHandle` contract and general engine lifecycle protocol.

For the full 169-task catalog, see [`0.2.0/README.md`](../0.2.0/README.md#case-catalog). For run options and leaderboard submission, see [Benchmark configuration](../../../docs/benchmarks/benchmark-configuration.md), [Versioning policy](../../../VERSIONING.md), and [Leaderboard submission](../../../docs/benchmarks/leaderboard-submission.md).
