# Run labs on a remote host

This guide is for operators who run the NIKA CLI and agent on one machine and the network lab plus MCP gateway on another.

Implementation: [`remote/server.py`](../../src/nika/remote/server.py) serves the lab API, and [`remote/workflows.py`](../../src/nika/remote/workflows.py) connects local workflows to it.

## Split responsibilities between hosts

| Side | Install | Responsibility |
|------|---------|----------------|
| **Local (agent host)** | `uv sync --no-group labs`; a [sandbox runtime](agent-sandbox.md) (sbx or E2B) | CLI entrypoint, agent process and its sandbox, canonical `results/` |
| **Remote (lab host)** | `./scripts/install.sh` ([options](installation.md)) | `nika remote serve`, labs, MCP gateway, runtime state |

## Set up the remote lab host

The daemon and the MCP gateways it opens serve plain HTTP; the token controls access but does not encrypt traffic. Run the lab host on a trusted private network, or connect the hosts through a VPN, so that the agent host reaches the daemon port and agent sandboxes reach the gateway ports over a protected path.

The daemon's token gives full control of the lab host: a client that holds it can start benchmark engine containers, which get the host's Docker socket and full privileges. Give the token only to trusted agent hosts. The daemon runs the engine that the agent host's release manifest names: the `engine.image` image if Docker has it or can pull it, otherwise an image built from `engine.tag` out of the lab host's checkout. It checks only that the image carries a NIKA commit label, so run releases whose engine images and Git references you trust, and fetch only trusted references into the lab host's checkout.

Lab nodes and agent sandboxes may reach the daemon's port, so the daemon answers only requests that carry its token, except `GET /health`. If `NIKA_REMOTE_TOKEN` is set in its environment, the daemon uses that value. Otherwise `nika remote serve` creates a token on first start, stores it in `remote_token` in the NIKA state folder (the checkout root by default), and logs that path.

Keep `remote_token`, and any `.env` that holds the token, outside every folder mounted into lab nodes. For example, Kathará's `hosthome_mount` setting mounts the daemon user's home folder into each node, so a checkout under that home exposes the token. Before you start the daemon, either leave `hosthome_mount` off or move the NIKA state folder out of the mounted folders. `NIKA_STATE_DIR` sets that folder, an absolute path, and with it `remote_token`, the runtime state (`runtime/`, including session records), and the caches (`.nika_cache/`). On a new lab host, set it before the first start. On a lab host that already has sessions, close them with `nika session close` before you change it, because NIKA does not see sessions recorded under the previous state folder. `.env` stays in the checkout, so if the checkout is in a mounted folder, do not put the token in its `.env`. If a token was exposed, delete `remote_token` (or change `NIKA_REMOTE_TOKEN`), restart the daemon, and update the token on the agent hosts.

Install the same NIKA revision, such as the same tag or commit, on the lab host and on every agent host, and check it out before you install. Choose a revision that includes the daemon token: a daemon from an older revision answers requests without one, and an agent host from an older revision sends none, so the lab host refuses its requests.

Before you start the daemon, make sure the firewall allows only these connections:

1. The daemon port (default `8700`) from the agent host.
2. The ephemeral MCP gateway ports that the daemon opens for each agent run, from the agent host and from the agent sandboxes. When the sandboxes run on another machine, such as an E2B server, check access from that machine's network. With the default `nika.mcp.gateway_port: 0`, the kernel picks each port from its ephemeral range; on Linux, `cat /proc/sys/net/ipv4/ip_local_port_range` prints that range. Allow that TCP range only from the trusted private or VPN sources.

Then install NIKA and start the daemon on the lab host's private or VPN address. If the installer adds your user to a group (such as `docker` or `clab_admins`) and asks for a new login shell, log in again, `cd` back into the checkout, set `NIKA_STATE_DIR` and `NIKA_REMOTE_TOKEN` again if you set them, and run the last two commands there:

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
git checkout --detach <revision>
./scripts/install.sh
source .venv/bin/activate
nika remote serve --host <private or VPN address> --port 8700
```

## Set up the local agent host

Use the revision that the lab host runs. This setup needs [uv](https://docs.astral.sh/uv/getting-started/installation/) on the agent host. `cp -n` creates `config/nika.yaml` from the example and keeps an existing one.

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
git checkout --detach <revision>
uv sync --no-group labs
cp -n config/nika.example.yaml config/nika.yaml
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

Add the lab host's token to `.env`: the daemon's `NIKA_REMOTE_TOKEN` if the lab host sets one, otherwise the contents of its `remote_token` file. The CLI sends it with every request.

```shell
NIKA_REMOTE_TOKEN=<lab host token>
```

Leave `enabled: false` for local labs.

Check connectivity:

```shell
uv run nika remote health
# or: uv run nika remote health --url http://<lab-host>:8700
```

`nika remote health` needs no token. `uv run nika session ps` also checks the token: with a wrong one, it fails with `401`.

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

A release that pins a benchmark engine runs that engine on the lab host, next to the environments it deploys. The engine must return each trial's agent session ID in its trial handle ([Trial records](../development/benchmark-contracts.md#trial-records)). Engine `543fcae713ea`, the current pin of release `0.2.0` (`engine.tag` in `benchmark/releases/0.2.0/RELEASE.yaml`), does not, so `0.2.0` cannot run on a lab host with that pin: `nika benchmark run` stops each trial before the agent starts and reports that the engine cannot run on a lab host. No release in this checkout pins a compatible engine yet. Until one does, a lab-host run needs a development manifest whose `engine.tag` you pinned to a compatible commit yourself, with no `engine.image`, so that the test host and the lab host both build the engine from that commit. Test that pin with `NIKA_CI_ENGINE_PINNED=1` ([Verify an integration](../development/benchmark-contracts.md#verify-an-integration)), and set `NIKA_CI_ENGINE_RELEASE`, `NIKA_CI_ENGINE_SPLIT`, and `NIKA_CI_ENGINE_TASK_ID` to that release, one of its splits, and one of its tasks, because the test otherwise selects a release 0.2.0 task ([Verify benchmark engines](../development/testing.md#verify-benchmark-engines)). Run it on a Docker host with `nika.remote.enabled: false`, because the test's `oracle` agent cannot run on a lab host, then run the release remotely with a sandboxed agent. Agents that run in the NIKA process instead of a sandbox, `mock` and `oracle`, read the trial's session and ground truth on the agent host, so `nika benchmark run` refuses them for every release with a pinned engine on a lab host, before it starts the engine. Use an agent that runs in a sandbox ([agent sandbox](agent-sandbox.md)).

1. If the release's `engine.image` is on the lab host or Docker can pull it, the daemon runs that image and needs no checkout of the engine's commit. Otherwise it builds the engine from `engine.tag`: on the lab host, fetch the repository with its tags (`git fetch origin --tags`), so its checkout contains that commit or tag. Check that the reference resolves to a commit with `git rev-parse --verify "<engine.tag>^{commit}"`. If it fails, fetch the branch that contains the commit explicitly, `git fetch origin <branch>`, or `git fetch --unshallow origin <branch>` when the clone is shallow, then check again. The daemon builds the engine image from that reference the first time a run needs it. In both cases it builds or pulls the release's lab images when a run first needs them.
2. Run the release from the agent host as usual:

   ```shell
   uv run nika benchmark run --release <version> -a <agent>
   ```

   The engine container uses the agent host's results path, so the lab host refuses a results directory inside a system folder such as `/var`, `/opt`, or `/usr`, or one that overlaps the NIKA runtime or cache folders. If the run stops with "overlaps a folder the engine container needs", rerun with `--result_dir` set to a folder outside them, such as `--result_dir "$HOME/nika-results/my-run"`.

The engine scores each trial on the lab host. The trial files it writes (`tool_calls.jsonl`, `submission.json`, `ground_truth.json`, `nika.jsonl`) are copied into the trial folders under the agent host's results directory when the agent finishes and when the trial is torn down, so `nika inspect` and `nika leaderboard submit` read them there. The run's provenance records the lab host's URL and its Docker and kernel versions.

`nika session close --session_id <id>` on the agent host tears a trial down through the engine on the lab host, started again from the image the run recorded.

> [!WARNING]
> If the agent host stops sending requests for 5 minutes, for example because the `nika benchmark run` process was killed or the network is down, the lab host aborts the run's open trials and stops its engine. The lab host refuses to start a trial that an old engine still holds, so before you rerun into the same results directory:
>
> 1. Check that the old `nika benchmark run` process has exited.
> 2. On the lab host, wait until `docker ps --filter name=nika-engine-` no longer lists the old run's engine container. A `could not abort trial <id>` line in the daemon log names a trial that may still be deployed.
> 3. On the agent host, run `uv run nika session ps`, which lists the lab host's sessions. Close each of the old run's trials that it still lists, including those named in the log, with `uv run nika session close --session_id <id>`, and run `uv run nika session ps` again to check that they are gone.
>
> Then rerun the command with `--resume --result_dir <original results directory>` to run the remaining trials.

Run one benchmark release run per lab host at a time. Each run admits heavy trials (`heavy_batch_size`) on its own, so two runs on one lab host can run heavy environments side by side.

## Operational constraints

- Keep `nika.remote.enabled` disabled in the lab host's `config/nika.yaml`. The daemon handles labs on that host.
