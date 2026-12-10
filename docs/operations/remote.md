# Run labs on a remote host

This guide is for operators who run the NIKA CLI and agent on one machine and the network lab plus MCP gateway on another.

Implementation: [`remote/server.py`](../../src/nika/remote/server.py) serves the lab API, and [`remote/workflows.py`](../../src/nika/remote/workflows.py) connects local workflows to it.

## Split responsibilities between hosts

| Side | Install | Responsibility |
|------|---------|----------------|
| **Local (agent host)** | `uv sync --no-group labs`; a [sandbox runtime](agent-sandbox.md) (sbx or E2B) | CLI entrypoint, agent process and its sandbox, canonical `results/` |
| **Remote (lab host)** | `./scripts/install.sh` ([options](installation.md)) | `nika remote serve`, labs, MCP gateway, runtime state |

## Set up the remote lab host

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
./scripts/install.sh
uv run nika remote serve --host 0.0.0.0 --port 8700
```

Ensure the local machine can reach:

1. The daemon port (default `8700`)
2. Ephemeral MCP gateway ports opened by the daemon for each agent run (firewall must allow them from the agent host)

## Set up the local agent host

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
uv sync --no-group labs
```

The `labs` group holds the Kathará and Docker SDK packages, which only the lab host needs.

Set up a [sandbox runtime](agent-sandbox.md#choose-a-sandbox-runtime), sbx or E2B, on this host; every agent runs in a sandbox.

In `config/nika.yaml`:

```yaml
nika:
  remote:
    enabled: true
    url: http://<lab-host>:8700
```

Leave `enabled: false` for local labs. Hands-on commands use no token (trust the network boundary); a benchmark release that pins an engine needs the lab host's token ([Run a benchmark release](#run-a-benchmark-release)).

Check connectivity:

```shell
uv run nika remote health
# or: uv run nika remote health --url http://<lab-host>:8700
```

## Run a workflow

With remote mode enabled, use the usual workflow commands:

```shell
uv run nika env run dc_clos -s s
uv run nika failure inject link_down --set host_name=client_1_1 --set intf_name=eth0
uv run nika session containers
uv run nika agent run -a mock
uv run nika session close -y
uv run nika eval metrics
```

Artifacts are copied to the local `{nika.result_dir}/{session_id}/` directory (default `results/{session_id}/`), and evaluation runs locally. Remote mode also applies to `nika benchmark run`; see [Run a benchmark release](#run-a-benchmark-release) for releases that pin a benchmark engine.

While `nika failure inject` and `nika agent run` execute, the agent host follows the remote `nika.jsonl` and `messages.jsonl` and appends new lines to the local copies about once a second, so you can watch a remote trial as it runs.

Rows written on the lab host carry `"origin": "remote"` and use the lab host's clock. The measured difference (agent host minus lab host) is stored as `remote_clock_offset_sec` in `run.json`.

Confirm that `results/<session_id>/` on the agent host contains the synced session files after the workflow. `nika session close -y` must also remove the lab from the remote host, and the sandbox of an interrupted agent run from the agent host.

## Run a benchmark release

A release that pins a benchmark engine, such as `0.2.0`, runs that engine on the lab host, next to the environments it deploys. Engine requests carry the lab host's token, so only agent hosts that hold it can start engines and trials there.

1. On the lab host, fetch the repository so its checkout contains the commit that the release's engine pins (`git fetch origin`). The daemon builds the engine image from that commit, and builds or pulls the release's lab images, the first time a run needs them.
2. Copy the lab host's token to the agent host. When `nika remote serve` starts without `NIKA_REMOTE_TOKEN` in its environment, it creates a token and logs the file that holds it. On the agent host, add the token to `.env`:

   ```shell
   NIKA_REMOTE_TOKEN=<token from the lab host>
   ```

3. Run the release from the agent host as usual:

   ```shell
   uv run nika benchmark run --release 0.2.0 -a <agent>
   ```

The trial files that the engine writes (`tool_calls.jsonl`, `submission.json`, `ground_truth.json`, `nika.jsonl`) are copied into the trial folders under the agent host's results directory when the agent finishes and when the trial is torn down. Scoring, `nika leaderboard validate`, and `nika leaderboard submit` read them there. The run's provenance records the lab host's URL and its Docker and kernel versions.

`nika session close --session_id <id>` on the agent host tears a trial down through the engine on the lab host, started again from the image the run recorded.

> [!WARNING]
> If the agent host stops sending requests for 5 minutes, for example because the `nika benchmark run` process was killed or the network is down, the lab host aborts the run's open trials and stops its engine. Rerun the command to resume the remaining trials.

Run one benchmark release run per lab host at a time. Each run admits heavy trials (`heavy_batch_size`) on its own, so two runs on one lab host can run heavy environments side by side.

## Operational constraints

- Keep `nika.remote.enabled` disabled in the lab host's `config/nika.yaml`. The daemon handles labs on that host.
