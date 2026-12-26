# Troubleshooting

Find the symptom on the host running your network environment, apply the matching fix and retry the same command. For agent startup or authentication failures, see [sandbox troubleshooting](agent-sandbox.md#troubleshoot-sandbox-runs).

| Symptom | Check |
| --- | --- |
| A lab fails to start or you interrupt startup | [Failed lab startup](#failed-lab-startup) |
| k3s or XRd exits during startup | [inotify limits](#host-inotify-limits-too-low-k3s--xrd) |
| Large or concurrent environments drop packets | [Neighbor table capacity](#host-neighbor-table-overflows-large-or-concurrent-labs) |
| `enterprise_branch` cannot create a VRF | [Kernel module](#host-kernel-lacks-the-vrf-module-enterprise_branch) |
| Containerlab runs out of memory or prompts for a password | [Deployment workers](#containerlab-deploy-oom-on-memory-tight-hosts) or [sudo access](#containerlab-deploy-or-link-faults-fail-with-a-sudo-password-prompt) |
| Firecracker reports `RemoteDisconnected` | [Image build](#firecracker-image-build-fails-with-remotedisconnected) |
| Containers lose connectivity after a route change | [Docker subnets](#host-routes-overlap-docker-subnets) |
| The Kathará plugin runs out of file descriptors | [File descriptor limits](#kathará-network-plugin-runs-out-of-file-descriptors) |

---

Use the diagnostics below to confirm the cause before changing host settings.

## Failed lab startup

If `nika env run` fails after registering a local session, NIKA attempts to close that session. Check the original error in the terminal and the session’s `nika.jsonl` if available. A validation contract can fail to save before any device starts.

If the session ID is already in use, check the existing run with `nika session ps` before retrying. A second start leaves the existing session intact. If the disk filled up, free space and check the runtime status even if `run.json` still shows the earlier state.

If the log contains `env_start_cleanup_failed`, run `nika session ps` and check the session ID. For a failed session that still appears, run `nika session close --session_id <id>` before retrying. The [validation artifacts](../../specs/scenario-validation.md#validation-flow-and-artifacts) show which checks ran.

## Host inotify limits too low (k3s / XRd)

<a id="k3s-controller-container-not-running-k8s_lab--llmd_lab"></a>

Raise `fs.inotify.max_user_instances` and `fs.inotify.max_user_watches` on the Docker host before you run `k8s_lab`, `llmd_lab`, or `iosxr_simple_bgp`. Many kernels default `max_user_instances` to `128`. k3s and Cisco XRd need far more, so those containers exit and NIKA fails lab verification.

| Scenario | What consumes inotify | Host requirement |
| --- | --- | --- |
| `k8s_lab`, `llmd_lab` | Privileged k3s nodes (`s`/`m`/`l`, default `m` = 6 nodes) and in-cluster components | One shared pool; concurrent labs compete |
| `iosxr_simple_bgp` | Each Cisco XRd Control Plane router (IOS XR ≥ 7.9.2) | About 4000 instances and 4000 watches per router |

XRd host prerequisites: [XRd host setup tutorial](https://xrdocs.io/virtual-routing/tutorials/2022-08-22-setting-up-host-environment-to-run-xrd).

### Match these symptoms

**`k8s_lab` / `llmd_lab`:** Lab verification aborts while the environment is still coming up (before failure injection):

```text
Lab verification aborted for 'k8s_lab__…': k3s node container(s) not running: ['controller']
```

`nika.jsonl` or the worker log records `env_verify_failed` with the same text. Tracker: [sands-lab/nika#54](https://github.com/sands-lab/nika/issues/54#issuecomment-5743222111).

**`iosxr_simple_bgp`:** Verification fails checks such as `router1_bgp_established` or `pc1_gateway_reachable` (lab `VERIFY_MAX_WAIT_SEC` is 480). `pc*` containers stay up; XR routers exit:

```shell
docker ps -a
docker logs <xr-router-container>
```

Router logs include:

```text
ERROR - Not enough inotify instance resource available for new XRd instance.
Current settings are 128 max_user_instances and …
[ERROR  ] Insufficient inotify resources
[ERROR  ] XRd hit a critical error during initialization and has aborted launch
```

### Cause

`fs.inotify.max_user_instances` or `fs.inotify.max_user_watches` is still at the kernel default, or you raised it with `sysctl -w` only. Values from `sysctl -w` disappear after reboot, kernel reset, or OOM recovery unless you persist them under `/etc/sysctl.d/`.

### If limits stay low

- XR or k3s containers exit while peer or PC containers still look healthy.
- Verify blames BGP, gateway, or the k3s controller; the host limit is the real fault.
- `nika env run`, `nika agent run`, and `nika benchmark run` for these scenarios stop before inject or agent work.
- `--batch-size` above `1` on Kubernetes scenarios starts multiple k3s labs and drains the pool faster.

### Fix

1. Read the current limits:

```shell
sysctl fs.inotify.max_user_instances fs.inotify.max_user_watches
```

2. Raise them for the running kernel:

```shell
sudo sysctl -w fs.inotify.max_user_instances=64000
sudo sysctl -w fs.inotify.max_user_watches=64000
```

3. Persist across reboot (path varies by distro). On many Debian/Ubuntu hosts:

```shell
echo 'fs.inotify.max_user_instances=64000' | sudo tee /etc/sysctl.d/99-nika-inotify.conf
echo 'fs.inotify.max_user_watches=64000' | sudo tee -a /etc/sysctl.d/99-nika-inotify.conf
sudo sysctl --system
```

4. List sessions, replace `SESSION_ID` with the affected session's ID, close it, and retry:

```shell
uv run nika session ps
uv run nika session close --session_id SESSION_ID
uv run nika env run iosxr_simple_bgp
```

Use `k8s_lab` or `llmd_lab` instead of `iosxr_simple_bgp` when that is the failing scenario.

### Confirm success

```shell
sysctl fs.inotify.max_user_instances fs.inotify.max_user_watches
```

Both values should be `64000`. After `nika env run`, lab verification completes: XR routers stay `Up`, or the k3s `controller` container stays running.

### Notes

- You do not need to rebuild Docker images or reload the XRd tarball.
- Keep the default `heavy_batch_size: 1` for runs that include `k8s_lab` or `llmd_lab`.
- A single quiet `nika env run k8s_lab` can pass with `max_user_instances=128` if `max_user_watches` is already large. Repeated k3s starts (for example full 0.2.0-style matrices) hit the limit sooner.
- After an OOM or hard reset, run the `sysctl` check again before the next XR or k3s lab.

## Host neighbor table overflows (large or concurrent labs)

Raise the kernel neighbor (ARP/NDP) table limits on the Docker host before you run large labs or several labs at once. One table serves every container network namespace on the host, and the kernel default `gc_thresh3` is `1024`. A `dc_clos` size `l` lab next to other labs, or a large ISP topology, can exceed it.

### Match these symptoms

- Lab verification passes, then hosts lose connectivity at random. BGP sessions sit in `Connect` or keep resetting, and name lookups or HTTP probes time out.
- `ping` inside a container prints `sendmsg: No buffer space available`.
- The host kernel log repeats:

```text
neighbour: arp_cache: neighbor table overflow!
```

### Cause

`net.ipv4.neigh.default.gc_thresh3` (or the IPv6 key) is still at the kernel default. When the shared table is full, the kernel cannot resolve a new next hop and drops the packet. Agents and verification then see symptoms that no injected fault caused.

### Fix

1. Check the kernel log and the current limits:

```shell
sudo dmesg | grep -c "neighbor table overflow"
sysctl net.ipv4.neigh.default.gc_thresh3 net.ipv6.neigh.default.gc_thresh3
```

2. Rerun the installer, which raises the limits and persists them in `/etc/sysctl.d/99-nika-neigh.conf`:

```shell
./scripts/install.sh --skip-images
```

Or set them by hand and persist them:

```shell
sudo tee /etc/sysctl.d/99-nika-neigh.conf <<'EOF'
net.ipv4.neigh.default.gc_thresh1=8192
net.ipv4.neigh.default.gc_thresh2=16384
net.ipv4.neigh.default.gc_thresh3=32768
net.ipv6.neigh.default.gc_thresh1=8192
net.ipv6.neigh.default.gc_thresh2=16384
net.ipv6.neigh.default.gc_thresh3=32768
EOF
sudo sysctl -p /etc/sysctl.d/99-nika-neigh.conf
```

3. Close the affected sessions and redeploy them. Labs that came up during the overflow can keep broken sessions.

### Confirm success

```shell
sysctl net.ipv4.neigh.default.gc_thresh3 net.ipv6.neigh.default.gc_thresh3
```

Both values are at least `32768`, and the overflow count in `dmesg` stops growing while labs run.

## Host kernel lacks the vrf module (enterprise_branch)

Every `enterprise_branch` Site Edge binds its business LANs to Linux VRF devices. Containers cannot load kernel modules, so the Docker host must provide `vrf`.

### Match these symptoms

Lab verification waits and times out before failure injection, with the overlay checks failing on every branch:

```text
Lab verification pending for enterprise_branch__…: … failed=[overlay_hq_corp_on_br1, overlay_hq_server_on_br1, e2e_br1_to_hq_server, …]
```

On a Site Edge, BGP sessions are `Established` with `0` prefixes, FRR shows the VRFs as `inactive`, and `/var/log/startup.log` contains:

```text
++ ip link add vrf_corp type vrf table 10
Error: Unknown device type.
```

### Cause

The running kernel has no `vrf` module. Ubuntu `-virtual` and cloud kernels ship `vrf.ko` only in `linux-modules-extra-<kernel>`. Without VRF devices, FRR cannot redistribute the LAN prefixes, so the overlay carries no routes.

### Fix

```shell
sudo apt-get install linux-modules-extra-$(uname -r)
sudo modprobe vrf
echo vrf | sudo tee /etc/modules-load.d/nika-vrf.conf
uv run nika session ps
uv run nika session close --session_id SESSION_ID
```

Replace `SESSION_ID` with the affected session's ID from `nika session ps`.

Re-running `./scripts/install.sh` does the same. After a kernel upgrade, install the matching `linux-modules-extra` package before the next `enterprise_branch` lab.

### Confirm success

```shell
lsmod | grep '^vrf'
uv run nika env run enterprise_branch -s s
```

Lab verification passes with `overlay_hq_*` and `e2e_*_to_hq_server` checks `true`.

## Containerlab deploy OOM on memory-tight hosts

Containerlab starts many Nokia SR Linux nodes and PC endpoints in one lab. Parallel create and wiring can push host RAM over the edge even when the running lab would fit. NIKA passes `clab deploy --max-workers` from `nika.lab.containerlab_max_workers` (default `2`) to limit that peak.

### Match these symptoms

- The Docker host becomes unresponsive or reboots while `nika env run … --backend containerlab` (or a Containerlab benchmark case) is still deploying.
- `dmesg` or `journalctl -k` shows an OOM killer entry for `dockerd`, `containerd`, or a `clab-*` container during deploy.
- Deploy fails or the host recovers after swap thrashing, then a wipe and retry sometimes succeeds on a quieter host.

Typical scenarios: `min3clos`, `isp_*` with `--backend containerlab` (especially topologies near the Containerlab size cap; see [SNDlib ISP scenarios](scenarios/isp-wan-vendor.md#sndlib-isp-scenarios)).

### Cause

`clab deploy` creates nodes and virtual wires concurrently. On hosts around 16 GiB RAM, several SR Linux starts at once can exceed available memory before steady-state RSS settles. Raising `heavy_batch_size` above `1` for Containerlab cases compounds the problem across labs.

### Fix

1. List sessions and replace `SESSION_ID` with the affected session's ID before closing it:

```shell
uv run nika session ps
uv run nika session close --session_id SESSION_ID
```

2. Lower deploy concurrency in `config/nika.yaml` (copy from `config/nika.example.yaml` if needed):

```yaml
nika:
  lab:
    containerlab_max_workers: 1
```

3. Keep the default `heavy_batch_size: 1` for runs that include Containerlab scenarios (see [configuration](configuration.md#benchmark-settings)).

4. Retry the same scenario:

```shell
uv run nika env run isp_dfn-bwin --backend containerlab
```

### Confirm success

Deploy completes and prints a `session_id=…`. During deploy, `ps` / `pgrep -a clab` shows `--max-workers 1` (or whatever you set). Host available memory stays above a small cushion instead of collapsing to near zero.

### Notes

- Lower workers slow deploy; they do not reduce steady-state memory once every node is up.
- If the environment is still too large after `containerlab_max_workers: 1`, use a smaller topology or a host with more RAM. Benchmark Containerlab ISP tasks use topologies with at most 11 SR Linux routers or 55 SONiC routers ([SNDlib ISP scenarios](scenarios/isp-wan-vendor.md#sndlib-isp-scenarios)), and task selection prefers the smaller ones.
- Setting details: [`nika.lab.containerlab_max_workers`](configuration.md#lab-lifecycle-settings).

## Firecracker image build fails with RemoteDisconnected

`RemoteDisconnected` means the HTTP peer closed the connection without a response. The guest may have run out of memory during deploy, or the daemon may have crashed for another reason.

Open `console.log` in the failed build directory (`runtime/firecracker/images/<key>.build/` by default; `<key>` is the id in the `[firecracker] building lab image` line). `nika firecracker clean` deletes abandoned builds, so read the log first. If it shows an OOM-kill, raise `nika.execution.firecracker.vm_memory_overrides` for the environment. See [VM size](firecracker.md#vm-size).

## Containerlab deploy or link faults fail with a sudo password prompt

Deploying a Containerlab environment, or injecting a link fault on one, stops with an error like this:

```text
Joining Containerlab wires failed: sudo: a password is required
```

```text
host command failed (tc qdisc replace dev veth1a2b root netem loss 30%): sudo: a password is required
```

### Cause

Every Containerlab environment joins node-to-node links on the host with `ip` and `tc`, and link faults then act on those host ends. NIKA runs `tc`, `ip`, `nsenter`, and `sh` through `sudo -n`, which fails instead of prompting when your user has no passwordless `sudo` rule for them. NIKA cannot change your sudoers policy.

### Fix

Add the sudoers rule from [Allow passwordless sudo for Containerlab](installation.md#allow-passwordless-sudo-for-containerlab), then re-run the same command.

### Confirm success

`sudo -n "$(command -v tc)" qdisc show dev lo` prints the loopback qdisc without a prompt. Deploying a Containerlab environment and injecting a link fault then succeed.

## Host routes overlap Docker subnets

By default, Docker gives the `docker0` bridge `172.17.0.0/16` and allocates new Docker networks from `172.17.0.0/16` to `172.31.0.0/16`, then `192.168.0.0/16`. Docker skips ranges that are already routed when it creates a network, but a route added later, for example by a VPN client or a change to the host network, can overlap a subnet Docker already uses. The VPN interface can own a different subnet, for example `172.19.1.0/24`, and still route those ranges into the tunnel. Reply packets for containers then leave through that route instead of the Docker bridge.

### Match these symptoms

**Containers have no internet access** while the host does:

```shell
docker run --rm alpine ping -c 2 1.1.1.1
```

The ping reports 100% packet loss, while `ping -c 2 1.1.1.1` on the host succeeds.

**`k8s_lab` / `llmd_lab`:** the lab deploys, but the host cannot reach the Kubernetes API port that the lab publishes. The k8s MCP tools and the submission step fail with connection resets, so agent runs on these scenarios do not finish.

### Cause

The route table has two routes for the Docker bridge subnet, and the kernel picks the VPN route. Check it:

```shell
ip route show 172.17.0.0/16
ip route get 172.17.0.2
```

This section applies when the output shows a route through the VPN interface, for example:

```text
172.17.0.0/16 via 172.19.1.1 dev tun0
172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1
172.17.0.2 via 172.19.1.1 dev tun0 src 172.19.1.13
```

The VPN client owns these routes, so NIKA cannot fix them from inside a lab.

### Fix

Move Docker to address ranges that no other host route covers. The VPN or host network configuration stays unchanged.

1. List the ranges the host already routes, and pick two private ranges that do not appear in the output. The example below uses `10.210.0.0/24` for `docker0` and `10.211.0.0/16` for new Docker networks.

```shell
ip route
```

2. List running NIKA sessions. Close only the sessions you own before restarting Docker. The restart in step 4 stops other Docker containers on this host too, so arrange a maintenance window if they are in use.

```shell
uv run nika session ps
uv run nika session close --session_id <YOUR_SESSION_ID>
```

3. Back up `/etc/docker/daemon.json` if it exists. Open it and add these keys to its top-level JSON object, keeping its other settings:

```shell
if sudo test -f /etc/docker/daemon.json; then
  sudo cp -a /etc/docker/daemon.json /etc/docker/daemon.json.bak
fi
sudoedit /etc/docker/daemon.json
```

Use these values with the unused ranges chosen in step 1:

```json
{
  "bip": "10.210.0.1/24",
  "default-address-pools": [
    {"base": "10.211.0.0/16", "size": 24}
  ]
}
```

4. Restart Docker:

```shell
sudo systemctl restart docker
```

### Confirm success

```shell
ip route get 10.210.0.2
docker run --rm alpine ping -c 2 1.1.1.1
docker network create nika-subnet-check
docker network inspect nika-subnet-check --format '{{json .IPAM.Config}}'
docker network rm nika-subnet-check
```

`ip route get` reports `dev docker0`, the container ping succeeds, and the new network gets a subnet from `10.211.0.0/16`. Re-run the failed `nika env run`, or resume the benchmark with `nika benchmark run … --resume`.

### Notes

- Existing Docker networks keep their old subnets. Networks that NIKA creates for new labs use the new pool.
- Pick ranges that lab topologies do not use for their own addresses. For example, `campus_lan` uses `10.200.0.0/24`.
- On Docker Desktop, set the same keys under **Settings > Docker Engine**.

## Kathará network plugin runs out of file descriptors

On long-running Linux benchmark hosts, deployment or teardown can stall if a Docker network plugin exhausts its file descriptor limit. Check which [Kathará network plugin](network-scenarios.md#backend-requirements) serves the affected links before restarting it.

### Diagnose the stall

`nika session close` or benchmark teardown stops returning, and `nika env run` can stall during deployment. `docker ps` may still work. Check the Docker daemon log:

```shell
sudo journalctl -u docker --since "-1h" --no-pager | grep -m3 "too many open files"
```

A plugin accept error identifies descriptor exhaustion:

```text
http: Accept error: accept unix /run/docker/plugins/katharanp.sock: accept4: too many open files
```

Find the affected network in `docker network ls`. Replace `NETWORK` with its name and match the driver to the plugin name in `docker plugin ls`.

```shell
docker network inspect --format '{{.Driver}}' NETWORK
```

Compare each process’s descriptor count with its limit. Match the plugin ID from `docker plugin ls` to the process’s control group.

```shell
docker plugin ls
for plugin_pid in $(pgrep -x katharanp); do
  echo "PID $plugin_pid"
  sudo cat "/proc/$plugin_pid/cgroup"
  sudo ls "/proc/$plugin_pid/fd" | wc -l
  sudo grep "open files" "/proc/$plugin_pid/limits"
  sudo ls -l "/proc/$plugin_pid/fd" | awk '{print $NF}' | sort | uniq -c | sort -rn | head
done
```

In one affected host, the plugin had 524288 descriptors, matching its hard limit, with most entries pointing to `anon_inode:[signalfd]`. Use your host's limit rather than this example as the threshold. A count that remains high after closing labs indicates retained descriptors; active labs also use descriptors for their interfaces.

### Recover the plugin

Restarting a plugin interrupts networking for **every environment using that plugin on the host**, including those of other worktrees and users. Coordinate downtime with their owners. Stop affected benchmark runs, list sessions and close each affected session if teardown still works.

```shell
uv run nika session ps
uv run nika session close --session_id SESSION_ID
```

If teardown hangs, restart the plugin after arranging downtime for the affected labs. Check the installed name and architecture tag with `docker plugin ls`. This example restarts the bridge plugin on an amd64 host.

```shell
sudo docker plugin disable -f kathara/katharanp:amd64
sudo docker plugin enable kathara/katharanp:amd64
```

Use the installed name for both commands (for example, the `:arm64` tag on ARM hosts). Restarting the plugin does not close NIKA sessions or remove their containers. Retry closing the affected sessions, then redeploy labs that you need.

To resume a benchmark, use the original run configuration and result directory with `--resume`. NIKA keeps valid completed trials and retries incomplete trials, including `outcome=infra_failed`. It reruns completed trials with `score_status=infra_error` only under the conditions in [Rerun trials with `infra_error`](cli-reference.md#rerun-infra-error-trials). Check the resume summary before continuing.

### Verify deployment and teardown

Repeat the descriptor count check. After closing the affected sessions, the count should be well below the limit. Run the checks against the Docker daemon where you restarted the plugin. If you use [remote execution](remote.md), confirm that the configured lab host runs that daemon.

To check the bridge plugin, deploy the small SDN Clos environment. Its switches, fabric manager and ONOS controller share a control LAN.

```shell
uv run nika env run sdn_l3_clos --size s
```

Use the printed `session_id` to ping ONOS from the fabric manager, then close the test session.

```shell
uv run nika exec --session_id SESSION_ID fabric_mgr ping -c 3 172.31.0.100
uv run nika session close --session_id SESSION_ID
```

To check the P2P plugin, start a small environment with PingMesh. Use the new `session_id` to ping the telemetry collector over the management network, then close the session.

```shell
uv run nika env run dc_clos -s s --telemetry pingmesh
uv run nika exec --session_id SESSION_ID client_1_1 ping -c 3 172.28.255.254
uv run nika session close --session_id SESSION_ID
```

For each plugin you restarted, confirm that the ping succeeds and that deployment and teardown finish. Monitor the descriptor count between benchmark runs. If it keeps growing after teardown, arrange another plugin restart before reaching the limit. Treat the restart as a recovery workaround for plugin descriptor exhaustion.

## Still stuck?

If the steps above do not clear the failure, ask on the [NIKA Slack community](https://sands-lab.github.io/nika/community/) or [open a GitHub issue](https://github.com/sands-lab/nika/issues/new) with the error text, `nika` / OS versions, how you launched the run (`nika env run …` or `nika benchmark run …`, including `--batch-size` when relevant), and the relevant logs from your result dir (`nika.jsonl`, `run.json`, `messages.jsonl`, worker logs under `trials/`). For XRd, attach `docker logs` from an exited router container.
