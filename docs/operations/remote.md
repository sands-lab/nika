# Run labs on a remote host

To run network environments on a dedicated Linux host, keep the CLI, agent sandbox and results on your local machine. The remote host deploys the network and serves its MCP tools.

> [!WARNING]
> The daemon uses plain HTTP. Use a trusted private network or VPN. Allow only the agent host to reach the daemon port (default `8700`). Allow that host and its sandboxes to reach the temporary MCP gateway ports. The daemon token grants control of the lab host, including privileged engine containers. Share it only with trusted operators and use trusted engine images and Git references.

## Split responsibilities between hosts

| Side | Install | Responsibility |
|------|---------|----------------|
| **Local (agent host)** | `uv sync --no-group labs`; a [sandbox runtime](agent-sandbox.md) | CLI entrypoint, agent process and its sandbox, canonical `results/` |
| **Remote (lab host)** | `./scripts/install.sh` ([options](installation.md)) | `nika remote serve`, labs, MCP gateway, runtime state |

## Set up the remote lab host

Use the same Git revision on both hosts. Keep `nika.remote.enabled` disabled on the lab host. Replace `<private-address>` with its private or VPN address.

The daemon reads `NIKA_REMOTE_TOKEN` or creates `remote_token` in the NIKA state directory (the checkout by default) and logs its path. Keep that file and any `.env` containing the token outside directories mounted into nodes or sandboxes. Disable Kathará’s `hosthome_mount` if it exposes the checkout. To move state, close existing sessions first and set `NIKA_STATE_DIR` to an absolute path before startup.

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
git checkout --detach <revision>
./scripts/install.sh
uv run nika remote serve --host <private-address> --port 8700
```

## Set up the local agent host

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
git checkout --detach <revision>
uv sync --no-group labs
cp -n config/nika.example.yaml config/nika.yaml
```

Set up the [agent sandbox](agent-sandbox.md#choose-a-sandbox-runtime). In [`config/nika.yaml`](configuration.md), enable remote execution and replace `<lab-host>` with the server's address.

```yaml
nika:
  remote:
    enabled: true
    url: http://<lab-host>:8700
```

Set `NIKA_REMOTE_TOKEN` in the agent host’s `.env` to the lab host’s token. Verify connectivity and access.

```shell
uv run --no-group labs nika remote health
uv run --no-group labs nika session ps
```

The health check is public. The session list requires authentication. If it returns HTTP 401, check that the tokens match.

## Run a workflow

On the agent host, try a task with your configured agent.

```shell
uv run --no-group labs nika agent run --problem dc_clos_s_link_down
```

Open [`nika inspect`](session-inspect.md) on the agent host to review the result.

---

Use the details below to check which runs support remote execution and how to compare timestamps from the two machines.

## Run a benchmark release

Use a [sandboxed agent](agent-sandbox.md). For pinned releases (`0.1.0`, `0.2.0`, and `0.3.0`), NIKA fetches the Git commit named by `engine.tag` in `RELEASE.yaml` on the lab host when missing; if the host is offline, fetch it ahead of time (for example, `git fetch origin release/0.3.0`). NIKA uses that commit to verify a cached engine image or build a new one.

```shell
uv run --no-group labs nika benchmark run --release 0.3.0 -a AGENT --result_dir results/my-run
```

Replace `AGENT` with the configured harness. The engine deploys and scores trials on the lab host. Inspect the copied results on the agent host. Close an interrupted trial there with `uv run --no-group labs nika session close --session_id ID`. If the connection fails, allow five minutes for the lab host to abort outstanding trials and confirm the old engine has stopped before retrying.

## Operational constraints

Set `nika.remote.enabled` to `false` on the agent host to return to local execution.

For runs without a pinned engine, NIKA copies session artifacts into `{nika.result_dir}/{session_id}/` on the agent host and evaluates them there. During failure injection and diagnosis, it updates the local `nika.jsonl` and `messages.jsonl` about once a second. Entries with `"origin": "remote"` use the lab host's clock. In `run.json`, `remote_clock_offset_sec` gives the agent host time minus the lab host time.
