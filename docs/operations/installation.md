# Installation

Audience: someone setting up NIKA on a Linux host for the first time.

## Default install

Use a Linux host with the [`vrf` kernel module](troubleshooting.md#host-kernel-lacks-the-vrf-module-enterprise_branch). Install `curl`, `git`, `sudo`, `iptables` for Kathará bridges and [Docker Engine](https://docs.docker.com/engine/install/). NIKA uses Python 3.12 or later. If it is missing, uv can download it during installation.

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
./scripts/install.sh
```

The installer checks Docker and the host `vrf` kernel module before changing anything and warns if `iptables` is missing. If your user cannot reach Docker yet, the installer adds it to the `docker` group and continues under that group.

The default installation keeps the following tools and files in the repository.

| What | Where |
| --- | --- |
| Kathará and the other Python deps | `.venv/` (or `UV_PROJECT_ENVIRONMENT`) |
| `clab` (Containerlab) and `gnmic` | `.venv/bin/`, pinned release binaries from GitHub, checked against the release checksums |
| uv, when it is not already on `PATH` | `.nika_cache/bin/uv`, linked as `.venv/bin/uv` |
| uv's package cache, and a uv-managed Python when the host has no Python 3.12+ | `.nika_cache/uv/`, unless you set `UV_CACHE_DIR` or `UV_PYTHON_INSTALL_DIR` |
| Runtime image caches and vendor downloads | `.nika_cache/` |
| `.env` and `config/nika.yaml`, when missing | the repository root |

NIKA puts its environment's `bin` directory first on `PATH` at startup, so it finds `clab` and `gnmic` in `.venv/bin` even when you call `.venv/bin/nika` without activating the environment. To keep everything inside the repository, activate the environment and run `nika` directly:

```shell
source .venv/bin/activate
nika env run dc_clos -s s
```

`uv run nika ...` also works, but uv then checks the environment on every call and keeps its cache in `~/.cache/uv`. NIKA itself never calls uv. The installer points the uv cache and uv-managed Python at `.nika_cache/uv/` only while it runs, so re-run `./scripts/install.sh` after `git pull` to update dependencies without touching your home directory. It does not change uv settings for your other projects.

Worktrees of the same repository share `runtime/` and `.nika_cache/` in the main checkout; see [State directory](configuration.md#state-directory).

Some parts still live outside the repository because they belong to the host:

- NIKA installs or enables two Docker network plugins for Kathará. `kathara/katharanp` provides Linux bridges for data links and shared LANs. `kathara/katharanp_p2p` connects telemetry endpoints directly. Each plugin uses the host architecture tag (`amd64` or `arm64`).
- Docker images and build cache, in Docker's data root (usually `/var/lib/docker`).
- The `clab` binary in `.venv/bin` is owned by root and setuid, as in Containerlab's own installer. Members of the `clab_admins` group run it as root. The installer uses `sudo` once to set this up and to create the group and add you to it. Open a new login shell afterwards. If `.venv` sits on a `nosuid` mount or a network home that refuses root-owned setuid files, the installer stops; install Containerlab system-wide with its [own installer](https://containerlab.dev/install/) and re-run, and NIKA uses that copy.
- The inotify, neighbor table, and `vrf` kernel settings described below, under `/etc`.

For faster Kathará setup and fault injection, NIKA uses the Docker host's `ip`, `tc`, `nsenter`, and `ethtool` when available with sufficient privileges. It can also run these operations through Docker. Containerlab requires `tc`, `ip`, and `nsenter` on the host. The installer warns if one is missing.

NIKA can compile eBPF classifiers locally with a BPF-capable `clang` and Linux headers. The `nika images prepare` command builds `nika/tc-bpf` for hosts without a local toolchain and `nika/skopeo` for fetching Kubernetes workload images. Skopeo uses the proxy variables and the inline `docker login` credentials from `~/.docker/config.json`. Credential helpers stay on the host.

The installer also raises `fs.inotify.max_user_instances` and `fs.inotify.max_user_watches` to at least `64000` and persists them in `/etc/sysctl.d/99-nika-inotify.conf`. `k8s_lab`, `llmd_lab`, and `iosxr_simple_bgp` fail at the kernel default. If the installer cannot change them, follow [Host inotify limits too low](troubleshooting.md#host-inotify-limits-too-low-k3s--xrd).

It raises the IPv4 and IPv6 neighbor table limits (`net.ipv4.neigh.default.gc_thresh1/2/3` and the IPv6 keys) to at least `8192`, `16384`, and `32768` and persists them in `/etc/sysctl.d/99-nika-neigh.conf`. All container network namespaces share one kernel neighbor table, and large or concurrent labs overflow the kernel default of `1024` entries and drop packets. If the installer cannot change them, follow [Host neighbor table overflows](troubleshooting.md#host-neighbor-table-overflows-large-or-concurrent-labs).

Scenarios with Linux VRF devices, such as `enterprise_branch`, need the host `vrf` kernel module, and the benchmark includes them. The installer loads the module and persists it in `/etc/modules-load.d/nika-vrf.conf`. When the module is missing, the installer stops before changing anything and prints the `linux-modules-extra` install command. See [Host kernel lacks the vrf module](troubleshooting.md#host-kernel-lacks-the-vrf-module-enterprise_branch).

Check that no other route on the host, such as one from a VPN or the host network, overlaps a subnet Docker uses (by default `172.17.0.0/16`–`172.31.0.0/16` and `192.168.0.0/16`). Overlapping routes break container networking and the Kubernetes API of `k8s_lab` and `llmd_lab`. See [Host routes overlap Docker subnets](troubleshooting.md#host-routes-overlap-docker-subnets).

## Runtime images

The installer ends by running `uv run nika images prepare`. It builds the local `nika/*` images that current environments and failures use, pulls the upstream images that non-vendor scenarios deploy or build on (`kathara/*`, `rancher/k3s`, Nokia SR Linux, and others) by their pinned digests, downloads the pinned SONiC virtual switch build, and caches the `k8s_lab` and `llmd_lab` workload archives and Helm charts under `.nika_cache/`. Environments then start without image builds or registry pulls. Vendor router images still need `--with-vendor-images` (see [Prepare vendor images](#prepare-vendor-images)).

A release that pins its own benchmark engine builds that engine on first use, and the engine builds or pulls the images an environment needs when it first deploys that environment. To build the engines in advance, run this and check that each release line reports `OK`:

```shell
uv run nika benchmark releases --all
```

The check can pull some missing upstream images. Keep registry and package repository access available for the first deployment. A pinned engine can require additional Docker network plugins, including VDE for benchmark release `0.2.0`.

Allow about 16 GB of disk space for the initial images and caches. Installation time depends on registry access and local build speed. Pass `--skip-images` to defer runtime images and network plugins to the first deployment that needs them.

List the images the step ensures:

```shell
uv run nika images list
```

## Upgrade an existing install

If your previous checkout used VDE for Kathará links, close its active sessions with that checkout before updating. Existing Docker networks keep their original driver. Start fresh sessions after upgrading to use [Linux bridges and direct telemetry links](network-scenarios.md#backend-requirements).

Re-run `./scripts/install.sh` after `git pull` or on a host with an older or partial install. Each run brings the host to what the current checkout needs and prints one line per change:

- Rebuilds a `nika/*` image when its Dockerfile, the files the Dockerfile copies, or a parent image changed. Builds carry an `io.nika.build-hash` label that records these inputs. Images built by older installers have no label, so they rebuild once.
- Tags `nika/*` images with the benchmark version (for example `nika/base:0.2.0` for nika-bench 0.2.0). When the current tag is missing but a build from another version (such as `nika/base:latest`) has the same build hash, the installer renames that tag instead of rebuilding. Otherwise it removes the old tag and rebuilds.
- Removes image tags that the current release no longer references, from repositories only NIKA uses (`nika/*`, legacy `kathara/nika-*`, `rancher/k3s`, MetalLB, llm-d, agentgateway, Routinator, Batfish, SR Linux, SONiC, and the vendor router images). It also removes the Docker copies of Kubernetes workload images that older releases pulled; those images now live only in `.nika_cache/k8s-images/`. Images used by any container are kept. Generic images such as `postgres` or `debian` are never pruned.
- Removes stale `.nika_cache/` entries: workload archives the labs no longer use, other Helm versions and charts, and RouterOS CHR downloads for other versions. User-supplied XRd tarballs and SNDlib traffic are kept.
- Reinstalls gnmic into `.venv/bin` when the `gnmic` on `PATH` differs from the pinned version, and installs Containerlab there when the `clab` on `PATH` is older than the minimum version. A newer Containerlab is kept, including one installed from a package by an older installer.
- Rewrites an inotify sysctl file from an older installer into the current format.

The installer preserves existing `.env` and `config/nika.yaml` settings, except when `--with-agentenv` adds the service credentials and selects the AgentENV sandbox runtime, or `--with-firecracker` selects Firecracker execution. When `config/nika.yaml` fails validation (for example, it uses a key that this version removed), the installer prints the validation error. Compare the file with `config/nika.example.yaml` and fix it.

If you used a custom `UV_PROJECT_ENVIRONMENT`, set it to the same path when you rerun the installer. Run subsequent commands using that environment's `bin/nika`.

If your previous configuration used Docker Sandboxes by default, keep it after upgrading with `.venv/bin/nika config set nika.sandbox.backend=sbx`.

A second re-run prints `No stale NIKA images` and builds nothing.

## Choose `main` or `dev`

Most users can skip this section. If you already cloned a branch, leave it alone: the installer does not change git unless you pass `--track`.

| Goal | Command | Git branch |
| --- | --- | --- |
| Run published benchmarks | `./scripts/install.sh --track stable` | `main` |
| Try newest scenarios and unfinished features | `./scripts/install.sh --track latest` | `dev` |

`--track` fails if you have uncommitted changes. Commit or stash first.

After `--track stable`, run cases with a frozen release, for example:

```shell
uv run nika benchmark run --release 0.2.0 --split test --result_dir results/my-run
```

## Install a sandbox runtime

NIKA runs every agent in a sandbox, so agent runs need a sandbox runtime. On a host with KVM, the installer can set one up. See [Choose a sandbox runtime](agent-sandbox.md#choose-a-sandbox-runtime) to compare them.

**AgentENV in Docker (default).** An open-source, E2B-compatible sandbox service that runs on this host and needs no account. It requires `/dev/kvm` and kernel 6.8 or later. The host must allow loading `ublk_drv` and running a privileged Docker container with access to `/dev`.

```shell
./scripts/install.sh --with-agentenv
```

The installer loads the `ublk_drv` kernel module and persists it in `/etc/modules-load.d/`, starts the privileged `nika-agentenv` container on `127.0.0.1:8800`, writes its key to `.env`, and points `config/nika.yaml` at it.

**Docker Sandboxes (sbx).** Docker's microVM sandboxes; they need a Docker account:

```shell
./scripts/install.sh --with-sbx
sbx login
.venv/bin/nika config set nika.sandbox.backend=sbx
```

If you set `UV_PROJECT_ENVIRONMENT`, use that directory's `bin/nika` for the configuration command.

The flag installs `docker-sbx` from Docker's apt repo, or runs `get.docker.com` with `SBX=1` when that package is unavailable. sbx ships only as a package, so this opt-in step uses apt. It skips the install when `sbx` is already on `PATH`.

sbx runs each sandbox as a KVM microVM, so your user needs read/write on `/dev/kvm`. When it lacks access, the installer adds you to the group that owns the device (usually `kvm`). Open a new login shell (or run `newgrp kvm`), then run `sbx daemon stop` so the next NIKA run starts the daemon with the new group. Without this, `sbx create` fails with `KVM error: Permission denied`. If `/dev/kvm` is missing, enable hardware virtualization (or nested virtualization on a VM).

**Without KVM**, use [E2B cloud](agent-sandbox.md#connect-to-e2b-cloud-or-another-e2b-compatible-service). See [Agent sandboxing](agent-sandbox.md) for credentials and runtime settings.

## Prepare vendor images

Skip this unless you need a lab that depends on a third-party router image (for example [`iosxr_simple_bgp`](network-scenarios.md#ios-xr-simple-bgp-scenario) or [`routeros_simple_bgp`](network-scenarios.md#routeros-simple-bgp-scenario)). Ordinary FRR and Containerlab labs do not need it.

Pass `--with-vendor-images` so the installer builds or loads those Docker images. Without the flag, nothing vendor-related is downloaded. Today's supported images:

| Scenario | Docker image | What you provide |
| --- | --- | --- |
| RouterOS | `vrnetlab/mikrotik_routeros:7.21.5` | Nothing. The script downloads CHR from MikroTik and builds the image. Needs `/dev/kvm`. |
| IOS-XR (XRd) | `ios-xr/xrd-control-plane:26.2.1` | A local Cisco `.tgz` (CCO / Modeling Labs). There is no public download URL. The installer accepts the CCO bundle as downloaded and loads the `*.dockerv1.tgz` image inside it. |

```shell
./scripts/install.sh --with-vendor-images
```

That prepares both images when possible: RouterOS always (CHR download + build), XRd when a local Cisco tarball is available. If the XRd image and tarball are both missing, an interactive install prompts you to download the Cisco `.tgz` (CCO / Modeling Labs) and place it under `.nika_cache/vendor/` before continuing; non-interactive installs warn and continue without XRd.

Vendor artifacts land under `.nika_cache/vendor/` (gitignored): XRd tarballs as `xrd-*.tgz`, CHR zip downloads, and the `hellt/vrnetlab` clone at `vrnetlab/`. Provide XRd via `--xrd-tarball`, `NIKA_XRD_TARBALL`, or a file in that directory. Override the cache root with `NIKA_VENDOR_CACHE`. If the target Docker image tag already exists, the step is skipped.

Manual fallback for each lab: [IOS-XR](network-scenarios.md#ios-xr-simple-bgp-scenario), [RouterOS](network-scenarios.md#routeros-simple-bgp-scenario).

## Set up Firecracker execution

Benchmark runs that deploy every environment from scratch spend most of their time outside the agent. [Firecracker execution](firecracker.md) restores each trial's environment from a saved microVM instead.

Prerequisites:

- An x86-64 host with KVM (`/dev/kvm`).
- At least 80 GiB of free disk on the disk that holds the checkout. The installer mounts a btrfs loop file at `runtime/firecracker` and leaves 20 GiB free for Docker images.

> **Warning:** The installer reserves half of the host's memory as huge pages. Other applications cannot use that memory until you [uninstall NIKA](#uninstall).

To set up the host and select Firecracker execution in `config/nika.yaml`:

```shell
./scripts/install.sh --with-firecracker
```

The installer ends with the steps it cannot do itself, such as a reboot. See [Set up the host](firecracker.md#set-up-the-host-once) for what it changes and how the memory and disk are sized.

## Allow passwordless sudo for Containerlab

Every Containerlab environment joins node-to-node links through host veths with `ip` and `tc`, then applies link faults (packet loss, corruption, rate limits, link down, and link flaps) on those host ends. NIKA runs `tc`, `ip`, `nsenter`, and `sh` on the host through `sudo -n`, so your user needs passwordless `sudo` for those commands. Kathará can run link operations in a Docker container with access to the host network when passwordless `sudo` is unavailable.

Check whether `sudo` asks for a password:

```shell
sudo -n "$(command -v tc)" qdisc show dev lo
```

If the command prints the loopback qdisc, you are done. If it prints `sudo: a password is required`, add a sudoers rule. `sh` runs the link-flap worker, so this rule gives your user root on the host; use a dedicated lab host or account if that matters to you.

```shell
echo "$USER ALL=(root) NOPASSWD: $(command -v tc), $(command -v ip), $(command -v nsenter), $(command -v sh)" \
  | sudo tee /etc/sudoers.d/nika-host-tc
sudo chmod 0440 /etc/sudoers.d/nika-host-tc
sudo -n "$(command -v tc)" qdisc show dev lo
```

The last command now prints the loopback qdisc without a password prompt.

## Uninstall

`./scripts/uninstall.sh` removes what the installer and NIKA runs created on the host. It asks for confirmation; pass `-y` to skip the prompt.

```shell
./scripts/uninstall.sh
```

| Removed | Kept |
| --- | --- |
| Running sessions, Kathará and Containerlab labs, the Batfish container, the AgentENV container | Docker and your docker group membership; sbx and your kvm group membership |
| Docker images NIKA built or pulled, including vendor router images, build parents such as `debian:bookworm-slim`, and legacy tags | A uv installed outside the repository |
| The Kathará Docker network plugins and `~/.config/kathara.conf` | apt packages that installers added: btrfs-progs, and clang and skopeo from older ones |
| `/etc/sysctl.d/99-nika-inotify.conf` and `/etc/sysctl.d/99-nika-neigh.conf`, with the original limits restored | The source tree |
| `/etc/sudoers.d/nika-host-tc` | `.env` and `config/` |
| The [Firecracker](firecracker.md) host settings: the userfaultfd udev rule, `/etc/sysctl.d/99-nika-hugepages.conf` with the original huge-page reservation restored, and the GRUB huge-pages file of older manual setups (its huge pages stay reserved until the next reboot) | |
| The `clab_admins` group, plus the Containerlab package, `/etc/containerlab`, and `/usr/local/bin/gnmic` that older installers added | `results/` |
| `.venv` (including `clab` and `gnmic`), `.nika_cache` (including uv and its cache, XRd tarballs, and CHR downloads), and `runtime/`, including [Firecracker](firecracker.md) images (a btrfs loop file mounted at `runtime/firecracker` is unmounted and its `/etc/fstab` line removed first) | Firecracker images in a `root` you set outside the checkout |

An image that a non-NIKA container still uses is kept, and the script prints its name. Pass `--prune-build-cache` to also run `docker builder prune -af`. The Docker build cache is shared with every build on the host, so only use this flag on a dedicated lab host.

If an installer older than this one raised the inotify limits, the original values were not recorded. The kernel defaults return after the next reboot.

To install again, run `./scripts/install.sh`.

## Related

- [Remote lab execution](remote.md): lab host vs agent host
- [Agent sandboxing](agent-sandbox.md): the sandbox runtime every agent runs in
- [Run configuration](configuration.md): `.env` and `config/nika.yaml`
