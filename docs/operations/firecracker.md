# Run benchmark trials in Firecracker (advanced)

With `nika.execution.mode: firecracker`, each trial of `nika benchmark run` runs its network in a disposable [Firecracker](https://firecracker-microvm.github.io/) microVM. The agent and its sandbox stay on the host. NIKA discards the VM after the trial. Firecracker mode applies only to `nika benchmark run`.

What the VM restores depends on the release manifest.

| Run | What the snapshot contains | What happens in each trial |
| --- | --- | --- |
| Working YAML matrix or release without an engine pin | A deployed, verified network for one environment variant | NIKA restores the network and injects the failure, or restores a case image with the failure already injected |
| Release with a [pinned benchmark engine](../development/benchmark-contracts.md#b-lifecycle-protocol) | The guest system, engine container image and runtime images | The pinned engine starts in the VM, deploys the network, waits for convergence and injects the failure |

## When to use it

Use `--release` for published tasks. Releases 0.1.0 and 0.2.0 [run their pinned engines](#run-a-release-with-a-pinned-engine) in disposable VMs. Each trial starts with the same system and images, then deploys the network and waits for convergence.

Passing a release's task file to `--config` runs an ad-hoc matrix with the current checkout's environments. A failure can target a node that exists only in the release's topology, so injection can fail even after the restored environment passes verification.

For runs without an engine pin, use Firecracker when you repeat tasks on a host or their environments take minutes to deploy. Before release 0.2.0 pinned its engine, restoring deployed labs reduced time outside the agent from 10.8 h to 0.9 h per Test run. The 85 tasks took 2 h 30 min including the one-time builds, down from 5 h 55 min. Restored labs gave the same scores as native ones with the mock agent. With a real agent, scores differed on some tasks in both directions (see [Compatibility and scores](#compatibility-and-scores)).

Firecracker execution needs:

* Linux on x86-64 with KVM, on bare metal or in a VM. Labs that run VMs
  themselves (RouterOS) do not work in a VM inside another VM.
* A btrfs or XFS filesystem for the images. See [Huge pages and disk](#huge-pages-and-disk) for space requirements.
* Memory to reserve as huge pages: the installer reserves half of the host's
  memory, which other applications can then no longer use (see
  [Huge pages and disk](#huge-pages-and-disk)).

Stay with native execution for a single run of a few tasks, where each
environment would be deployed once anyway, or on a host without KVM, the
disk or the memory to reserve as huge pages.
[Performance reference](#performance-reference) has the measurements per
environment, including build time, disk use and break-even point.

## Set up the host (once)

Run the installer with `--with-firecracker` from the NIKA checkout, as a user
with `sudo`:

```shell
./scripts/install.sh --with-firecracker
```

Complete the steps the installer lists, typically a new login shell and sometimes a reboot. Return to the checkout and run `source .venv/bin/activate`. Then run [a release with a pinned engine](#run-a-release-with-a-pinned-engine) or [a working matrix or release without an engine pin](#run-a-working-matrix-or-a-release-without-an-engine-pin).

The installer makes these changes, which persist across reboots:

| Setting | What the installer does |
|---|---|
| KVM access | Adds you to the group that owns `/dev/kvm`. |
| Huge pages | Reserves half of the host's memory as 2 MiB huge pages, now and at boot (`/etc/sysctl.d/99-nika-hugepages.conf`), or keeps a larger reservation the host already has. |
| userfaultfd | Gives the `kvm` group access to `/dev/userfaultfd` (`/etc/udev/rules.d/99-nika-userfaultfd.rules`). The page server that restores copies onto huge pages uses it. |
| Firecracker root | Mounts a btrfs loop file, `runtime/firecracker.img`, at `runtime/firecracker` through `/etc/fstab`, unless the root is already on btrfs or XFS. It installs `btrfs-progs` with apt when `mkfs.btrfs` is missing. |
| Kathara network plugin | Installs it in the host's Docker. The base image copies it, with the runtime images and the k8s and Helm caches that the installer prepares, because the VM has no network of its own. |
| Run config | Sets `nika.execution.mode: firecracker` in `config/nika.yaml`. |

[Uninstalling NIKA](installation.md#uninstall) unmounts and deletes the loop
file and removes the huge-page and userfaultfd settings, restoring the earlier
huge-page reservation. Your `kvm` group membership and `config/nika.yaml` stay.

Firecracker itself needs no installation. On first use NIKA builds
Firecracker 1.17 with its nested virtualization patch in a Rust container,
which takes about 3 minutes. Upstream Firecracker snapshots lose the state of a
hypervisor in the guest, so restored labs that run VMs (vrnetlab images such as
RouterOS) crash without the patch. Those labs also need KVM nested
virtualization; the installer checks it and tells you when it is off.

### Huge pages and disk

Every running copy holds its VM memory in huge pages, and the reserved memory is
unavailable to everything else. A copy uses huge pages only for the memory its
lab uses (`nika firecracker list` shows it per lab image: about 1 GiB for small
Kathara labs, 2–5 GiB for ISP, k8s and SR Linux labs), but it can grow to its
full `vm_memory`. A VM that finds the pool empty crashes, so the runner admits a
trial only while the pool holds its full `vm_memory`. Half of the host's memory
runs several copies at once; the largest labs of release 0.2.0 need 20 GiB for
one. To change the reservation, edit `vm.nr_hugepages` (in 2 MiB pages) in
`/etc/sysctl.d/99-nika-hugepages.conf` and reboot.

The installer frees the page cache and compacts memory before it reserves the
pages. When the host's memory is too fragmented to find enough contiguous 2 MiB
blocks, it asks you to reboot; the reservation then happens at boot.

NIKA keeps the base image, lab and case images, trial copies and its Firecracker
build in `runtime/firecracker/` in the NIKA checkout. Trial disks are
copy-on-write clones of lab image disks, which needs btrfs (or XFS), and on
btrfs NIKA stores images zstd-compressed. The installer sizes the loop file to
the free space of the disk that holds `runtime/`, minus 20 GiB for Docker
images, and at most 150 GiB; it stops when that leaves less than 60 GiB. A loop
file that outgrows the real free space stops with I/O errors. On a Kubernetes
node, keep the disk well below 85%: kubelet then deletes every unused Docker
image.

Before release 0.2.0 pinned its engine, the Test split used 12 GiB for the base image and 23 GiB for [deployed labs](#per-environment) on btrfs. For XFS without compression, budget about 3.5 times that space. For a pinned engine, allow space for its system, engine and runtime images. NIKA starts a build only while the root has room for the VM's whole `vm_memory` per running build (see [VM size](#vm-size)). Rebuilding the base briefly needs room for two bases.

To keep the images elsewhere, such as on a separate disk, set
`nika.execution.firecracker.root` to a directory on btrfs or XFS before you run
the installer.

## Base image

For runs without an engine pin, the base image contains Ubuntu, Docker, NIKA and the host's runtime images. It includes any [RouterOS and Cisco XRd images](installation.md#prepare-vendor-images) on the host and the SONiC virtual switch if you downloaded it with `nika images prepare`. The first build takes about 20 minutes. NIKA rebuilds the base when the host's runtime images, Kathara plugins or base setup change. Lab images receive the current checkout separately.

For these lab images, NIKA first builds the checkout's `nika/*` images on the host when they are missing or outdated, as a native deploy does, and then rebuilds the base with them. Other NIKA checkouts on the same host share these image tags. When one with different Dockerfiles deploys a lab while the base image is built, the build stops with an error that names the image; run it again when the other checkout is idle.

The base is assembled in Docker containers, so it needs no `sudo`. The VM has no
network of its own: while it is built, it reaches the network through a proxy on
the host, over vsock.

## Run a release with a pinned engine

Both bundled releases meet the [trial records requirement](../development/benchmark-contracts.md#trial-records). Use only trusted engines. The guest daemon requires a NIKA commit label on the image. If your clone lacks the commit in `engine.tag`, fetch the release branch with `git fetch origin release/0.2.0` or `git fetch origin release/0.1.0`.

Choose a task whose runtime images the guest can build or pull. The VM does not copy vendor images from the host. For a task that depends on a host-only image such as Cisco XRd, [prepare the image on the host](installation.md#prepare-vendor-images) and use native execution.

To run the first trial of the Dev DNS delay task from release 0.2.0, follow these steps.

1. [Set up the Firecracker host](#set-up-the-host-once) and [a sandbox runtime](agent-sandbox.md#set-up-the-runtime). [Configure a sandboxed agent](../agents/agent-implementations.md) in `config/nika.yaml` and supply its model credentials. The host agents `mock` and `oracle` require native execution.
2. In `config/nika.yaml`, set `nika.execution.mode: firecracker`, `nika.remote.enabled: false` and `nika.execution.firecracker.case_images: false`. Each VM runs its own NIKA Remote daemon.
3. Run the command below from the checkout root. Use a new result directory for each run.

```shell
uv run nika benchmark run --release 0.2.0 --split dev --task-id dc_clos__dns_lookup_latency__h6cf5d9fef358__t01 --result_dir results/vm-check
```

Check that `results/vm-check/run.json` records `provenance.engine.firecracker: true` and that `provenance.engine.commit` starts with `5abbbbc3d90f`. In the trial's `run.json` under `results/vm-check/trials/`, look for `status: finished`, `outcome: success` and `score_status: scored`.

The first run loads the engine image into a separate guest system and runs the image builder bundled with the engine. The builder needs access to the image registries and package repositories through the host's build proxy. NIKA stops the proxy before saving the snapshot. A disposable VM lists the release's tasks before the trials start.

Trials with the same engine, release split, runtime image requirements and VM size can share a snapshot. NIKA sizes each VM from the scenario the engine reports and the scenario's CPU and memory overrides. The pinned releases use scenario settings for VM sizing. Heavy trials still follow `heavy_batch_size`. The case timeout includes deployment and convergence.

## Run a working matrix or a release without an engine pin

For a working matrix, run

```shell
nika benchmark run --config benchmark/working/cases.yaml
```

For a release whose manifest has no `engine` block, run `nika benchmark run --release <version> --split test` with the directory name under `benchmark/releases/`. Both commands schedule trials as follows.

1. **Lab images first.** Before any trial starts, it builds the lab images the
   run needs and does not have yet, several at a time (bounded by vCPUs and huge
   pages). Trials then only restore, and `--case-timeout` does not include a
   build. If a build fails, each trial of that variant retries it within its own
   case timeout.
2. **One variant at a time.** Trials of the same environment variant run next to
   each other, so its lab image's memory file stays in the page cache.
3. **Admission by memory.** `--batch-size` caps concurrent trials. A trial
   also waits until the huge pages free at the start of the run can hold its
   copy's whole `vm_memory`, so a running copy never finds the pool empty. Heavy
   labs (k8s, Containerlab, size `l`) no longer run alone: a restore costs them
   no more than a light lab.

### Huge pages

Firecracker execution uses the 2 MiB huge pages reserved during [host setup](#set-up-the-host-once). NIKA loads each page into the restored microVM on first access. The first commands can take longer when the host has to read those pages from disk.

The scheduler budgets the full `vm_memory` for each running copy, even if the microVM touches only part of its memory. For [case images](#case-images-optional), NIKA first reads the lab image into the host page cache and applies the saved memory changes in a private mapping.

`huge_pages: false` remains for experiments only. Copies then run on 4 KiB
pages, and every page a lab touches after a restore costs a separate fault,
which is expensive on hosts that are themselves VMs. Lab daemons can miss their
watchdog deadlines (for example FRR's `watchfrr` exits), and with case images,
where each copy receives its own memory from the page server, a `docker exec`
in the lab takes 7–9 s while several copies restore at once.

### VM size

For runs without an engine pin, NIKA reserves 2 GiB for guest services. It adds the platform budget for each router and 64 MiB for each node without a platform budget. Kathará controllers and telemetry infrastructure receive their declared budgets when those are larger. If deployment checks available memory, NIKA allocates at least the deployment estimate plus the guest reserve.

NIKA rounds the total up to whole GiB and enforces the environment's memory minimum. If the environment has no minimum and the routers have no platform budget, `vm_memory` sets the minimum.

For example, `isp_pdh` without telemetry needs 6 GiB on SONiC and 20 GiB on SR Linux. The corresponding CPU budgets are 4 and 12 vCPUs. For profiles with a per-router CPU budget, NIKA adds one guest vCPU to the router total and rounds up to at least `vm_cpus`. Other environments use their built-in vCPU count or fall back to `vm_cpus`. See [scenario startup performance](../benchmarks/scenario_perf.md#sonic-containerlab) for measured Containerlab memory.

NIKA warns when a build leaves less than a quarter of the VM memory free. To increase memory, raise `vm_memory_overrides` for that environment, or for one variant with `<scenario>@<device_profile>`. This example raises the SONiC allocation for `isp_pdh` without telemetry from 6 to 8 GiB.

```yaml
nika:
  execution:
    firecracker:
      vm_memory_overrides:
        k8s_lab: 12GiB
        isp_pdh@sonic: 8GiB
```

Use `vm_cpus_overrides` the same way for vCPUs (`isp_pdh: 16` or `isp_pdh@sonic: 6`). Both override maps take precedence over the sizes above. Few vCPUs per VM keep one copy's bursts (verification, injection, the agent's commands) from starving the copies next to it.

### Case images (optional)

Case images work only with the in-process engine. A pinned engine deploys the network in each VM and requires `case_images: false`.

Restoring a deployed lab still leaves verification and failure injection before the agent starts. Before release 0.2.0 pinned its engine, injection took 50–110 s for several `dc_clos`, `enterprise_branch`, `campus_lan`, `k8s_lab` and `llmd_lab` tasks. Verifying `isp_pdh` (SR Linux) took tens of seconds per trial.

To avoid repeating injection for an unscheduled task with one failure, save the VM after injection as a *case image*. The failure must have a supported symptom check. NIKA must also capture a healthy baseline for that check before injection. If either requirement is missing, the build fails. Set `case_images: false` to run the affected tasks from the healthy lab image.

To enable case images, use the following setting in `config/nika.yaml`.

```yaml
nika:
  execution:
    firecracker:
      case_images: true
```

Each trial of a task with a case image resumes from the saved injected state, so time-dependent failures such as flapping continue from the snapshot. Healthy tasks, scheduled tasks and tasks with multiple failures use the lab image.

A case image stores the compressed memory changes and the disk blocks that changed since the lab image. Before release 0.2.0 pinned its engine, case images used a median of 32 MiB per task and 3.5 GiB for the Test split. The first restore may read the lab image from disk. Later trials can use the host page cache. See [per-environment measurements](#per-environment) for build times, storage and break-even points.

## What changes in a trial

For a release with a pinned engine, the run's `run.json` records `provenance.engine.firecracker: true` and the engine image ID. The frontend copies the engine's trial files from the VM. In each trial's `nika.jsonl`, the [lifecycle stages](../development/benchmark-contracts.md#lifecycle-stages) include deployment and teardown. The `setup` stage covers VM restore, engine startup and network deployment. NIKA discards the VM after the stages finish.

For a working matrix or release **without an engine pin**, the following changes apply.

* A trial's results directory has the same files as a native trial, plus:
  * `image.nika.jsonl`: the image build's events;
  * `run.json` → `firecracker`: restore timings and the lab image used.
  * `env_stop` records that the lab was discarded with its VM copy;
    `failures_ended` and `session_cleared` come from the VM.
* Restored environment images resume transient protocols before failure injection. In `enterprise_branch`, Linux WireGuard edges retain their peers and running configuration while renegotiating session keys. Linux invalidates old sending keys when the VM generation changes. NIKA briefly suppresses handshake initiations at one end of each tunnel to prevent simultaneous retries from colliding, then removes its temporary rules. RouterOS peers keep their restored state, and NIKA records unsupported recovery in the environment logs.
* When verifying a healthy lab image, NIKA runs full checks after protocol recovery. Otherwise it uses the configured [verification depth](configuration.md#runtime-validation). If the task requests PingMesh, NIKA waits for a fresh scrape and checks for anomalies. A trial can start with unverified latency when the probes lack enough history. Set `verify_after_restore: false` to skip healthy lab image verification, including the PingMesh check. Protocol recovery still runs.
* After restoring a [case image](#case-images-optional), NIKA checks both the injected failure and its observable symptom against the saved baseline. Both checks must pass before the agent starts. Verification can take up to ten minutes, but the trial’s `--case-timeout` can end it sooner.
* Lab-host events in `nika.jsonl` and `messages.jsonl` carry
  `"origin": "remote"` and stream to the host about once a second.
* Teardown discards the VM copy instead of undeploying the lab.
* Resume, retries, `--case-timeout` and `--batch-size` work as in native runs.
  Copies that a crashed run left behind are deleted when the same results
  directory runs again, or by `nika firecracker clean`.

### Forwarding state

To check whether restoring a deployed network changes IPv4 routes or next hops, set `NIKA_FIRECRACKER_VERIFY_FIB=1` for a working matrix or a release without an engine pin. For example, run

```shell
NIKA_FIRECRACKER_VERIFY_FIB=1 nika benchmark run --config benchmark/working/cases.yaml
```

The check selects separate lab and case images, so the first run may rebuild them. Pinned engines deploy the network after restore and skip this check.

NIKA compares each supported router's Linux forwarding information base (FIB) with the routes and next hops saved for that image. It checks FRR and SONiC routers without sending traffic. A mismatch stops the trial and names the affected routers in the error and the `lab_image_restore` event. If the environment has no supported routers, NIKA records `unsupported`.

### Clock

The guest resumes its saved UTC clock, uptime and protocol timers. Advancing the clock to host time can make a running service's PID file appear older than boot and prevent a restart. `run.json` records the difference between the agent and lab clocks as `remote_clock_offset_sec`.

* Agent timing metrics use host timestamps only.
* `nika inspect` shifts lab-host rows onto the host clock, so the timeline stays
  in order; the lab's own time is kept as `lab_timestamp`.
* The log files themselves keep the lab-host time.

## Manage lab images

Lab images and restored trials record the native VDE helper image ID so you can identify their forwarding implementation. Fresh guests install the helper before deployment; existing snapshots use their saved hub. The helper reduces forwarding overhead while preserving Kathará’s port capacity and flooding behavior.

| Command | Effect |
|---|---|
| `nika firecracker list` | Lab and case images, whether trials would still use them, and trial copies (running or orphaned) |
| `nika firecracker clean` | Release orphaned trial copies; delete stale lab and case images (any key input changed) and abandoned builds. Builds in progress and images that running trials restore from are kept |
| `nika firecracker clean --all` | Also delete every lab and case image |

Lab and case images stay after a run, so later runs (other agents, more trials,
reruns) reuse them; [Per environment](#per-environment) lists the disk each one
takes. To delete the ones a run used when it ends, set:

```yaml
nika:
  execution:
    firecracker:
      clean_after_run: true
```

Lab images are keyed by:

* environment variant, including the [telemetry](network-scenarios.md#telemetry) the task requests. Tasks that list the same telemetry in different orders share an image when their other deployment parameters match.
* code that runs in the VM: `src/` and `pyproject.toml`, without host-only code
  (agents and their sandboxes, LLM clients, evaluation, `nika inspect`, the
  TUI and NIKA's Firecracker host code), so changing an agent keeps the lab images;
* the host's lab deploy settings (`nika.lab`, `runtime_validation`,
  `static_validation`, `k8s`), which the image deploy uses;
* base image;
* VM size, huge-page setting and [forwarding state verification](#forwarding-state).
* Firecracker binary, since a lab image restores only with the binary that saved
  it.

A change to any of these builds a new lab image on the next run, and `list`
marks the old one stale. A case image is keyed by its lab image and its task, so
a new lab image also builds new case images.

Stale images are not deleted automatically, because another checkout may still
use them. Run `nika firecracker clean` after updating NIKA. A build that would
leave the Firecracker root without room for its snapshot fails at once and asks
you to clean up.

## Performance reference

These measurements apply to runs **without an engine pin**. The runner builds one lab image per environment variant. A lab image
build costs about one native deploy and holds 0.3–4 GiB; after that, a trial
restores its lab in seconds instead of deploying and undeploying it.

For release 0.2.0 (test split, 85 tasks × 3 trials), measured before the release
pinned its engine, on a 16 vCPU host that is itself a VM, with huge pages:

| | Native | Lab images | Lab and case images |
|---|---:|---:|---:|
| One-time builds (VM time) | — | 1.5 h | 1.5 h + 2.0 h |
| Disk | — | 12 GiB base + 23 GiB | 12 GiB base + 23 GiB + 3.5 GiB |
| Time outside the agent per run (255 trials) | 10.8 h | 0.9 h | 0.1 h |
| Builds pay for themselves after | — | the first run | about 2.4 more runs |
| Measured wall time, 85 trials 8 at a time | 5 h 55 min | 1 h 55 min, plus 35 min of builds | — |

*Time outside the agent* covers deploy or restore, verification, injection and
teardown. It excludes the agent's own run, which can take longer with many
copies at once (see below). A *run* is every task of the split with 3 trials
each. [Case images](#case-images-optional) are optional and pay off only when
the same tasks run again.

Native runs also take longer in wall time because heavy labs (k8s, Containerlab,
size `l`) run alone; Firecracker trials run side by side. With 6–8 copies at
once, tools that probe the network (ping meshes, HTTP tests) took 20–150%
longer in their median than in the native run, which ran fewer trials at once.

While a lab image is built, its snapshot temporarily needs the VM's whole
`vm_memory` of free disk (see [VM size](#vm-size)). Disk sizes are with btrfs, where NIKA stores
images zstd-compressed (about 3.5× smaller); on XFS they are uncompressed. See
[Huge pages and disk](#huge-pages-and-disk).

### Compatibility and scores

Restored labs behave like freshly deployed ones:

* All 29 environment variants of release 0.2.0 ran from lab images with the
  mock agent, with the same scores as native runs.
* Full test-split runs (85 tasks × 3 trials) with Claude Code and with Codex,
  both on Qwen3-Coder-Next-FP8 and each agent in its sandbox, finished all 255
  trials; both runs are on the [NIKA leaderboard](https://sands-lab.github.io/nika/leaderboard/).
  Claude Code also ran each task once natively: on these 85 tasks, Firecracker
  scored higher on 11, lower on 11 and the same on 63.
* RouterOS and Cisco XRd labs restored with their BGP sessions up and scored as
  in native runs; their agents started 2.3 s and 3.4 s after the trial began,
  instead of 70 s and 120 s.

### Per environment

*Per trial* is the median time outside the agent. *Pays off after* is the number
of runs of that environment's tasks after which its builds have cost less than
the time they saved. Case images count failure tasks only; healthy tasks
restore the lab image.

| Environment | Tasks | Native, per trial | Lab image: build, disk | Firecracker, per trial | Pays off after (runs) | Case images: builds, disk | With case images, per trial | Case images pay off after (more runs) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `campus_lan` l | 6 | 196 s | 241 s, 973 MiB | 27 s | 0.08 | 702 s, 417 MiB | 2 s | 1.6 |
| `campus_lan` m | 6 | 103 s | 154 s, 655 MiB | 5 s | 0.09 | 280 s, 134 MiB | 2 s | 5.8 |
| `campus_lan` s | 4 | 87 s | 106 s, 379 MiB | 10 s | 0.12 | 267 s, 81 MiB | 2 s | 2.7 |
| `dc_clos` l | 2 | 296 s | 280 s, 573 MiB | 11 s | 0.16 | 98 s, 60 MiB | 2 s | 3.3 |
| `dc_clos` m | 3 | 67 s | 91 s, 358 MiB | 7 s | 0.17 | 151 s, 52 MiB | 2 s | 3.8 |
| `dc_clos` s | 2 | 36 s | 61 s, 358 MiB | 3 s | 0.31 | 139 s, 31 MiB | 3 s | 0.5 |
| `enterprise_branch` l | 5 | 81 s | 169 s, 399 MiB | 6 s | 0.15 | 388 s, 164 MiB | 2 s | 5.9 |
| `enterprise_branch` m | 4 | 64 s | 89 s, 317 MiB | 11 s | 0.14 | 318 s, 86 MiB | 2 s | 2.3 |
| `enterprise_branch` s | 3 | 43 s | 61 s, 287 MiB | 9 s | 0.20 | 133 s, 54 MiB | 2 s | 2.1 |
| `isp_abilene` s | 1 | 80 s | 152 s, 338 MiB | 6 s | 0.69 | 66 s, 40 MiB | 2 s | 5.3 |
| `isp_dfn-bwin_ebgp_rtbh` s | 1 | 97 s | 113 s, 328 MiB | 6 s | 0.41 | 40 s, 42 MiB | 3 s | 4.5 |
| `isp_di-yuan` s | 1 | 92 s | 145 s, 328 MiB | 18 s | 0.66 | 171 s, 42 MiB | 2 s | 3.4 |
| `isp_geant_ebgp_rpki` m | 2 | 640 s | 661 s, 430 MiB | 7 s | 0.17 | 201 s, 106 MiB | 2 s | 6.4 |
| `isp_germany50` l | 1 | 111 s | 126 s, 512 MiB | 12 s | 0.42 | 141 s, 73 MiB | 2 s | 4.7 |
| `isp_pdh` s | 1 | 237 s | 574 s, 2.8 GiB | 117 s | 1.59 | 449 s, 179 MiB | 5 s | 1.3 |
| `k8s_lab` | 6 | 344 s | 460 s, 4.2 GiB | 23 s | 0.08 | 924 s, 506 MiB | 2 s | 2.8 |
| `llmd_lab` | 5 | 207 s | 258 s, 4.3 GiB | 20 s | 0.09 | 859 s, 457 MiB | 3 s | 3.2 |
| `min3clos` | 1 | 115 s | 207 s, 1.4 GiB | 10 s | 0.66 | 151 s, 64 MiB | 3 s | 7.2 |
| `p4_dc_fabric` l | 1 | 187 s | 192 s, 389 MiB | 9 s | 0.36 | 56 s, 34 MiB | 2 s | 2.8 |
| `p4_dc_fabric` m | 1 | 106 s | 123 s, 328 MiB | 12 s | 0.44 | 48 s, 23 MiB | 5 s | 2.2 |
| `p4_dc_gateway` l | 5 | 173 s | 193 s, 471 MiB | 17 s | 0.08 | 350 s, 185 MiB | 3 s | 1.7 |
| `p4_dc_gateway` m | 7 | 88 s | 118 s, 379 MiB | 8 s | 0.07 | 281 s, 143 MiB | 2 s | 2.7 |
| `p4_dc_gateway` s | 7 | 70 s | 89 s, 338 MiB | 11 s | 0.07 | 391 s, 139 MiB | 3 s | 2.2 |
| `sdn_l3_clos` l | 4 | 298 s | 283 s, 860 MiB | 8 s | 0.08 | 237 s, 262 MiB | 2 s | 4.0 |
| `sdn_l3_clos` m | 2 | 130 s | 168 s, 840 MiB | 4 s | 0.22 | 50 s, 38 MiB | 2 s | 6.4 |
| `sdn_l3_clos` s | 4 | 82 s | 114 s, 901 MiB | 10 s | 0.13 | 248 s, 123 MiB | 2 s | 2.4 |

Lab images pay off within the first run for every environment except `isp_pdh` in the table, which used 4 vCPUs. Those SR Linux environments now get 12 (see [VM size](#vm-size)). Case images pay off after 0.5–7 more runs, depending on how long injection takes.

## Limitations

* **Labs that run VMs themselves** (vrnetlab RouterOS) need KVM nested
  virtualization and NIKA's Firecracker build (see
  [Set up the host](#set-up-the-host-once)). Run NIKA on bare metal or in a VM,
  not in a VM inside another VM. There the router VM would run four levels deep,
  and each level multiplies the cost of its VM exits (about 13× per level,
  measured on an AMD host whose hypervisor exposes only `npt` and `nrip_save`).
  The router VM then spends all its time on timer interrupts, never leaves its
  BIOS, and verification fails. Labs without inner VMs work at any depth. These
  labs are tested on AMD; the Intel (VMX) path is implemented but not tested.
* **Huge pages are required.** Without them (`huge_pages: false`), restored
  labs run slowly for their first minute, and much longer when several case
  images restore at once (see [Huge pages](#huge-pages)).
* **Only benchmark runs use Firecracker.** `nika env run`, `nika case run` and
  task-mode `nika agent run` still deploy from scratch.
