# Run release 0.1.0

Use this release to evaluate a diagnosis agent on the [original incidents](../../benchmark/releases/0.1.0/README.md). [Install NIKA](../operations/installation.md) from Git and [configure your agent](../agents/agent-implementations.md). Before running:

- Load the WireGuard kernel module (`sudo modprobe wireguard`); `rip_small_internet_vpn` in both splits fails to deploy without it.
- Keep `agent.submission.mode: structured` in `config/nika.yaml`; release `0.1.0` allows structured submission only and rejects `unstructured` before starting.
- Fetch the Git commit pinned in the [release manifest](../../benchmark/releases/0.1.0/RELEASE.yaml) on the lab host even if the engine image is already installed.

```shell
git fetch origin release/0.1.0
uv run nika benchmark list --release 0.1.0 --split test
uv run nika benchmark run --release 0.1.0 --split test --result_dir results/0.1.0-test
```

Check the trial results under `results/0.1.0-test/trials/`. For one trial, append `--task-id TASK_ID__t01` using an ID from the selected split. Use a new directory when changing engines.

Some incidents have weak symptoms or reveal hints about the cause. The release preserves these conditions. Compare runs with the same split, task definitions and scoring policy. The paper reports accuracy over randomized targets. This release scores fixed targets with RCA F1. Earlier checkouts also used a different task collection under the same version number.
