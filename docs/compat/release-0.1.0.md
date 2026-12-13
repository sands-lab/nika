# Run release 0.1.0

Release `0.1.0` is the benchmark of the NIKA paper. Use this page to rerun its tasks with the current NIKA, for example to evaluate an agent on the paper's incidents. For new results, run the latest release; `nika benchmark releases` lists them.

The release's [README](../../benchmark/releases/0.1.0/README.md) describes its tasks: the Test split holds the paper's 150 incidents, and the Dev split holds the release's original held-out tasks.

## Before you start

- [Install NIKA](../operations/installation.md) from a Git clone and [set up an agent](../agents/agent-implementations.md) with a working model endpoint. Release preflight does not check the agent. The [`oracle` agent](../benchmarks/oracle-solver.md) cannot solve 0.1.0 tasks: it builds each reference diagnosis from the failures and environments in the installed NIKA, which no longer include 0.1.0's, so it abstains and each trial counts as `agent_failed`.
- Load the WireGuard kernel module (`sudo modprobe wireguard`). The `rip_small_internet_vpn` environment, used in both splits, starts a WireGuard tunnel and fails to deploy without it.
- The steps below use native execution on the host's Docker. To run a task with a sandboxed agent on another host or in a VM, follow the [NIKA Remote](../operations/remote.md#run-a-benchmark-release) or [Firecracker](../operations/firecracker.md#run-a-release-with-a-pinned-engine) instructions.
- Use structured submission, the only submission mode the release allows and NIKA's default. If your configuration sets `agent.submission.mode` to `unstructured` in `config/nika.yaml`, set it to `structured`; otherwise the run is rejected before it starts.
- The release pins its engine to a commit on the `release/0.1.0` branch. If your clone does not have that commit, fetch it:

  ```shell
  git fetch origin release/0.1.0
  ```

## Run the release

1. Optionally, check the release before the run, which performs the same check:

   ```shell
   uv run nika benchmark releases --all
   ```

   The first check builds the engine image. The 0.1.0 line reports `OK` when the engine lists the Test split's tasks and both split files match the manifest. The check can pull missing upstream images, and the engine builds any missing NIKA lab images when it first deploys each environment, so the first run may still need access to the container registries and package repositories. If an image tag on the host points to an image the release did not deploy, the check stops and names the tag to pull or rebuild.

2. Run the Test split:

   ```shell
   uv run nika benchmark run --release 0.1.0 --split test \
     --result_dir results/0.1.0-test
   ```

   Each trial writes its run metadata, ground truth, submission, and scores to `results/0.1.0-test/trials/<trial>/`.

`nika@0.1` and `nika-bench@0.1.0` also select this release.

## What runs

The release pins a [benchmark engine](../development/benchmark-contracts.md#frontend-and-benchmark-engine) on the `release/0.1.0` branch. The engine runs the paper's environments, failures, and MCP tools with the release's scoring, so the installed NIKA's scenario catalog and failure registry do not affect these tasks. [Compare results](#compare-results) explains how that scoring differs from the metric the paper reports. Each run records the engine commit in its provenance.

The engine differs from the paper's code in one correction, which changes what the agent encounters on 9 Test tasks and 2 Dev tasks; the README's [Corrections](../../benchmark/releases/0.1.0/README.md#corrections) section describes it.

## Known limitations

NIKA does not re-audit the 0.1.0 tasks. The release predates the current task review, so some tasks inject a fault with weak or no observable symptoms, and some expose hints to the root cause. Scores on those tasks measure the 0.1.0 task, flaws included.

## Compare results

A Test run covers the paper's 150 incidents, but its scores are not directly comparable with the paper's. The paper reports RCA accuracy from two runs per model, with fault targets selected at random for each run ([§4.2](https://arxiv.org/html/2512.16381v1#S4.SS2)). This release scores with `rule-based-v2`, ranks by RCA F1 on `(resource, fault_type)`, runs 3 trials per task by default on the fixed targets in `test.yaml`, and its correction changes 9 Test tasks. Compare agents by running each on this release.

Earlier NIKA versions ran a different 0.1.0 task collection on restored labs in the installed NIKA. Those runs have different task IDs, so leaderboard validation reports them as release drift, and their scores are not comparable with runs on the pinned engine.
