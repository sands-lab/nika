# Network incident dataset

This dataset lets you train and evaluate models that troubleshoot IP networks from recorded evidence, without running a network yourself. Each **task** is one recording of an emulated IP network. The network runs normally for about two minutes, then a **fault** is introduced, and recording continues for about four more minutes. Healthy tasks follow the same schedule without a fault. Device state, monitoring data, and network-test results are saved as plain files.

The data comes in two forms:

- **Full recordings**: everything recorded, from every device of the network. One task holds millions of tokens of text, so use them to build your own inputs or features.
- **Prompts** of at most 30,000 tokens, ready for a language model: each prompt shows a sample of one recording, a subset of its devices, that always contains the evidence of the fault when there is one. Each task has 10 prompts with different samples. You can build prompts for a smaller budget with one command. See [Prompts for language models](#prompts-for-language-models).

A model reads a task's evidence and answers three questions; each task's `answer.json` holds the reference answers:

1. Is something wrong? (yes/no)
2. Where is the fault? (a device, an interface, or a link)
3. What kind of fault is it? (for example, a wrong default gateway)

![Overview: an emulated network, three kinds of evidence, one folder per task](figures/overview.png)

## What is recorded

The networks are built from real routing and server software: Linux hosts, FRRouting routers, DNS, DHCP and web servers, programmable switches, and Kubernetes clusters. They carry realistic background traffic, such as users browsing web servers.

Three kinds of evidence are recorded. Which files exist depends on the network's devices, and every task of the same network has the same files, so the file list never hints at the fault:

| Evidence | What it is | Examples |
| --- | --- | --- |
| **Device state** | The output of the commands an engineer would type on each device, captured at the end of the task | interface addresses, routing table, ARP table, firewall rules, BGP/OSPF neighbors, running configuration, process list, service configuration, logs |
| **Monitoring** | What a monitoring system collects continuously | per-interface and TCP/IP counters every second, device syslog, flow records (who talked to whom, how much) |
| **Network tests** | Tests run from end hosts throughout the task | ping between hosts, web page loads, DNS lookups, throughput measurements, traceroutes |

Together they connect a cause to its effects. For example, a PC with a wrong default gateway shows that route and an unresolved neighbor entry in its device state, its network tests fail for destinations outside its subnet, and its monitored traffic drops.

## How a task is recorded

![Timeline of one task: healthy period, fault, faulty period, snapshots, continuous monitoring and tests](figures/timeline.png)

- Monitoring and network tests run for the whole task, so you can compare the healthy and faulty periods.
- Device state is captured twice: shortly before the fault and at the end. Only the end state is part of the default model input (see [`full/before_fault/`](#dataset-layout)).
- Each task has a simulated **alert time**, 10 to 40 seconds after the fault, marking when troubleshooting could start. Healthy tasks get an alert time on the same schedule, so its presence does not reveal a fault. The exact fault time is only in `answer.json`.

The default input covers the whole recording, so it supports diagnosis after the fact. To evaluate diagnosis at alert time instead, keep only measurements up to the alert time and leave out the final device state.

## Get the dataset

The recorded tasks are published on Hugging Face as [`nika-bench/nika-incident-recordings`](https://huggingface.co/datasets/nika-bench/nika-incident-recordings). You do not need NIKA or a network emulator to use them.

1. Open the [dataset page](https://huggingface.co/datasets/nika-bench/nika-incident-recordings), sign in, and request access. Downloads work once the request is approved.
2. Install the Hugging Face CLI and log in with an [access token](https://huggingface.co/settings/tokens) that can read.

   ```bash
   pip install -U huggingface_hub
   hf auth login
   ```

3. Download the dataset.

   ```bash
   hf download nika-bench/nika-incident-recordings --repo-type dataset --local-dir dataset
   ```

To fetch only some tasks, name what you need. Tasks are grouped by fault type, so this command fetches every task of one fault type plus the index:

```bash
hf download nika-bench/nika-incident-recordings --repo-type dataset --local-dir dataset \
    --include "incidents/bgp_hijacking/*" --include index.csv
```

To fetch only the prompts, without the full recordings, use `--include prompts_30k.jsonl` instead.

## Dataset layout

```text
dataset/
├── README.md                        this page, with the figures in figures/
├── index.csv                        one row per task: fault type, network, size, times, path
├── fault_types.json                 per network, the fault types a prompt lists
├── prompts_30k.jsonl                all prompts with their answers, one per line
└── incidents/<fault_type>/<task_id>/
    ├── answer.json                  the answer, with the fault time and the views that prove it
    ├── topology.png                 network diagram
    ├── full/                        the whole recording
    │   ├── task.json                network description, devices and their roles
    │   ├── timeline.json            recording start and end, alert time
    │   ├── devices/<device>/        device state, one text file per command group
    │   ├── controllers/             SDN or programmable-switch controller state, when the network has one
    │   ├── telemetry/               prometheus/<metric>.csv, syslog.log, netflow.csv
    │   ├── probes/                  ping mesh, web and DNS checks, throughput tests, traceroutes
    │   └── before_fault/devices/    device state 30 s before the fault
    └── prompts_30k/
        ├── sample_01.txt ... sample_10.txt   the task's 10 prompts as plain text, without the answer
        └── build_checks.jsonl       how each prompt was built; names the faulty device
```

`<fault_type>` is `healthy` for a task without a fault; a task with several faults joins their types with `+`. Task IDs such as `dc_clos-0cee4113` name the network, never the fault.

Keep out of the model input:

- `answer.json` and `build_checks.jsonl`, which hold the answer.
- File paths and `index.csv`, which name the fault type. Give a model file contents only.
- `full/before_fault/`, by default: comparing it with the end state makes configuration faults much easier to spot. Include it only when you evaluate diagnosis with a known pre-fault snapshot, and report that choice.

## Explore it in your browser

The dataset explorer is a local web dashboard. It shows each task's topology, device state, monitoring data and network tests on a shared time axis, and its prompts, and keeps the answer hidden until you reveal it. Build it with Docker straight from GitHub and point it at the downloaded folder:

```bash
docker build -t nika-dataset-explorer \
    "https://github.com/sands-lab/nika.git#feat/offline-evidence-recorder:scripts/offline_recording/explorer"
docker run --rm -p 8050:8050 -v "$PWD/dataset:/data:ro" nika-dataset-explorer
```

Then open <http://localhost:8050>. The [explorer README](explorer/README.md) explains how to run it without Docker and what you can do in it.

![Dataset explorer: task list, topology graph, timeline with the alert, and per-second traffic rates](explorer/docs/screenshots/overview.png)

## Use the full recordings

Load the task index, one task's answer for scoring, and its evidence with pandas:

```python
import json
from pathlib import Path

import pandas as pd

root = Path("dataset")
tasks = pd.read_csv(root / "index.csv").set_index("task_id")

folder = root / tasks.loc["dc_clos-0cee4113", "path"]
answer = json.loads((folder / "answer.json").read_text())  # for scoring only, never model input

task = folder / "full"
info = json.loads((task / "task.json").read_text())
routes = (task / "devices" / "client_1_1" / "routes.txt").read_text()
rx = pd.read_csv(task / "telemetry/prometheus/node_network_receive_bytes_total.csv", parse_dates=["time"])
pings = pd.read_json(task / "probes/pingmesh.jsonl", lines=True)
```

`answer.json` has `is_anomaly`, `fault_category`, and `root_causes`, a list of `fault_type` and `resource_id` pairs. A `resource_id` names the faulty device (`node/client_1_1`) or one of its interfaces (`interface/br1_edge/wg_hq`); a task can list several. The prompts' `answer` uses the same format. A healthy task has `is_anomaly` set to `false`, an empty list, and `null` in the other fields. `fault_injected_at` is the fault time, `oracle_input` records how the fault was introduced, and `evidence_views` names the views that prove the fault as `device/view`, such as `client_1_1/routes` for `full/devices/client_1_1/routes.txt` (empty for a healthy task).

Each Prometheus CSV has a `time` column and one column per device or interface, such as `client_1_1{device=eth0}`. Columns named `*_total` are cumulative counters: to get a rate, subtract consecutive values and divide by the time between them.

> [!IMPORTANT]
> A whole task is too large for a language-model prompt. In the sample, one task holds 5.6 to 30 MB of text (roughly 1.4 to 7.6 million tokens), mostly one-second counters, flow records, and, in programmable-switch networks, per-packet measurements. Select files, downsample the counters, or summarize them before building a prompt, or use the [prompts](#prompts-for-language-models) built for this.

## Prompts for language models

A whole recording does not fit in a prompt, so each prompt shows a **sample** of it: up to 10 devices with 3 **views** each, plus summaries that cover the whole network. A view is one device-state file, such as the routing table, or a summary of one device's counters, logs or flows. When there is a fault, the sample always contains the views that prove it, mixed with views that have nothing to do with it, so a model has to find the evidence the way an engineer would.

![From a recording to a prompt: the full recording on the left, one prompt with 10 sampled devices and 3 views each on the right](figures/sampling.png)

Every prompt has the same four parts:

1. The network description.
2. Network tests over the whole network (ping mesh, web and DNS checks, throughput tests), summarized before and after the alert.
3. The sampled devices with 3 views each. Every view is cut to a similar size, so no device stands out by the amount of text.
4. The list of fault types and the answer format.

The devices are chosen in three ways:

- **Evidence group**: the views that prove the fault, on the device that holds them, and the same views on 2 peer devices of the same role. They are the views an engineer would check to confirm this fault; for a wrong default gateway, for example, the PC's routes, neighbors and interfaces.
- **Decoy group**: the evidence pattern of a fault recorded in the same network, placed on other devices of the same roles and mirrored the same way. It shows what an evidence group looks like when nothing is wrong there. Patterns are picked in proportion to how often each fault occurs in the dataset; a network with no recorded fault borrows the patterns of all faults.
- **Random devices and views** fill the remaining slots, chosen from the whole recording.

A healthy task gets two decoy groups and no evidence group, so prompts with and without a fault have the same shape and length. Because decoys copy the same network's faults, each kind of view and each device role appears about as often in prompts with a fault as in healthy prompts of that network, so neither gives the answer away. Run-specific values (times, ages, IDs, process numbers, MAC addresses, keys and passwords) are masked or replaced with names that are consistent within one prompt.

Each task yields 10 prompts that draw different samples. They share the evidence views, the network description and the network tests, so they are 10 samples of one example, not 10 independent examples. Split training and evaluation data by `task_id`, never by prompt.

`prompts_30k.jsonl` uses the prompt-completion chat format that Hugging Face TRL reads for supervised fine-tuning and for reinforcement learning:

| Field | Content |
| --- | --- |
| `prompt` | the prompt as one user message |
| `completion` | the reference answer as one assistant message (JSON text) |
| `answer` | the same answer as an object, for reward functions: `is_anomaly` and `root_causes` with `resource_id` and `fault_type` |
| `id`, `task_id`, `sample` | the prompt, its task and the sample number (1 to 10) |
| `network`, `fault_type` | for grouping; `fault_type` is `healthy` when there is no fault |
| `tokens` | prompt length in `cl100k_base` tokens |

Load it with Hugging Face `datasets` and split by task, so that no task appears on both sides:

```python
from datasets import load_dataset

ds = load_dataset("json", data_files="dataset/prompts_30k.jsonl", split="train")
tasks = sorted(set(ds["task_id"]))
test_tasks = set(tasks[::4])  # pick your own; whole tasks only
train = ds.filter(lambda x: x["task_id"] not in test_tasks)
test = ds.filter(lambda x: x["task_id"] in test_tasks)
```

### Build prompts for another token budget

The published prompts are at most 30,000 tokens long. To fit a model with a smaller context window, build your own set from the downloaded dataset, which must include the full recordings. You need [uv](https://docs.astral.sh/uv/) and two scripts from this folder, [`build_prompts.py`](build_prompts.py) and [`prompt_text.py`](prompt_text.py), saved next to each other; NIKA is not needed. For example, for prompts of at most 16,000 tokens:

```bash
uv run --with tiktoken python build_prompts.py dataset --max-tokens 16000
```

The command writes `prompts_16k.jsonl` and a `prompts_16k/` folder per task into the dataset folder, next to the published `prompts_30k`. Each prompt uses at most 95% of the budget in `cl100k_base` tokens, which leaves room for other tokenizers. Running it again with the same options gives the same prompts.

Views shrink only down to a size that keeps the evidence whole; below that, a smaller budget shows fewer devices, each still with 3 views of similar size. Random devices leave first, then one decoy group (its peers first), and last the peers of the remaining group. The command prints, per task, the token range, whether the evidence is present, and how many devices and decoy groups the prompts kept; each prompt's `build_checks.jsonl` line records `decoys_fitted`, `first_group_peers` (peers kept of those placed) and `evidence_intact`.

> [!WARNING]
> The warning `only 0 decoy group(s) fit` means the network is too large for the budget. In a prompt with a fault, the evidence is then the only mirrored group, so a model can narrow the fault down to a few devices without diagnosing it. Healthy prompts of that network lose a decoy group the same way, so prompts with and without a fault still look alike. The prompts are written anyway, so that every network and fault stays in the set: leave out the tasks a warning names, or choose a larger budget, when you need the full difficulty. With 16,000 tokens, this affects three networks of the sample: the campus network, the backbone with BGP, and the programmable gateway.

## Example: a wrong default gateway

![Topology of the dc_clos network: two spines, four leaves, one web server and two clients per rack](figures/example-topology.png)

In task `dc_clos-0cee4113`, `answer.json` says that `client_1_1` was given a wrong default gateway. The evidence shows it from three sides:

- **Device state** of `client_1_1`, from `full/devices/client_1_1/routes.txt` and `neighbors.txt`: the default route points to an address with no answering neighbor.

  ```text
  default via 10.0.1.254 dev eth0
  10.0.1.254 dev eth0 INCOMPLETE
  ```

- **Network tests**, from `full/probes/`: after the fault, the ping mesh reports 9 unreachable host pairs, all involving `client_1_1`, and web checks from `client_1_1` fail for every server except the one in its own rack.
- **Monitoring**, from `full/telemetry/prometheus/node_network_transmit_packets_total.csv`: apart from throughput tests to its own rack, `client_1_1` sends about 150 packets per minute after the fault instead of several thousand.

Task `dc_clos-366c1886` records the same network without a fault and has the same files, which makes it a useful comparison. Every network in the sample has such a healthy task.

## Networks in the sample

The sample holds 18 tasks. Each row pairs a task with a fault and a healthy task of the same network.

| Network | Task with a fault | Fault | Healthy task |
| --- | --- | --- | --- |
| Data center leaf-spine fabric (BGP) | `dc_clos-0cee4113` | wrong default gateway on a PC | `dc_clos-366c1886` |
| Campus network with DHCP, DNS, web servers and a load balancer (OSPF) | `campus_lan-37b38822` | rogue DHCP options point PCs to a wrong DNS server | `campus_lan-18c9eca7` |
| Branch offices connected by VPN tunnels (WireGuard) | `enterprise_branch-f34d86d9` | wrong VPN peer key | `enterprise_branch-90e02097` |
| Internet-provider backbone modeled on the US Abilene network (IS-IS, SONiC routers) | `isp_abilene-f4518f14` | IS-IS authentication mismatch between two routers | `isp_abilene-4c3b2e97` |
| The same backbone with BGP between its routers (IS-IS, BGP, FRRouting routers) | `isp_abilene-da4e0cf1` | a router announces a prefix it does not own (BGP hijack) | `isp_abilene-d10d5706` |
| Kubernetes cluster behind a data center network (BGP) | `k8s_lab-b7b160ba` | cluster DNS cut off by a firewall rule | `k8s_lab-32804999` |
| Data center fabric of programmable switches (P4) | `p4_dc_fabric-e5ae4e69` | missing forwarding table entry | `p4_dc_fabric-ca84867b` |
| Programmable gateway with load balancing and packet-level measurements (P4) | `p4_dc_gateway-289fb50c` | TCP SYN flood from a client | `p4_dc_gateway-5f284e9d` |
| Switches programmed by a central controller (OpenFlow, ONOS) | `sdn_l3_clos-3f56d2a0` | a higher-priority forwarding rule hides the intended one | `sdn_l3_clos-87fe5603` |

---

## Record more tasks

This part is for whoever produces the dataset. Set up [NIKA](../../README.md) first and run the commands from the repository root. A recorder collects the evidence on a fixed schedule in place of a troubleshooting agent; it makes no diagnosis.

1. Choose the networks and faults to record. Each selector is `network:fault[:size]`; use `healthy` as the fault for healthy tasks.

   ```bash
   uv run python scripts/offline_recording/make_cases.py \
       dc_clos:host_incorrect_gateway:s dc_clos:healthy:s -o recording.yaml
   ```

2. Record them. `NIKA_TELEMETRY_PROFILE=fine` turns on one-second monitoring.

   ```bash
   NIKA_TELEMETRY_PROFILE=fine uv run nika benchmark run \
       --config recording.yaml --agent recorder --result_dir results/recording -y
   ```

3. Build the dataset folder and draw the topologies. The export accepts several result folders. It also writes the Hugging Face dataset card (`README.md`) with the figures it needs, and stores the evidence views and fault types that prompt building needs, so that users can build prompts without NIKA.

   ```bash
   uv run python scripts/offline_recording/export_dataset.py results/recording -o dataset
   uv run scripts/offline_recording/topology/draw_topology.py dataset
   ```

4. Build the prompts. They are written into the dataset folder; `--max-tokens` sets another budget (default 30000). Before publishing, read the command's warnings and its balance check: for each network, it compares how often each kind of view and each device role appears in prompts with and without a fault, and marks a gap of 0.15 or more with `FLAG`. A flagged view kind can give the answer away without any reading of the evidence.

   ```bash
   uv run --with tiktoken python scripts/offline_recording/build_prompts.py dataset
   ```

5. Publish the folder. You need a Hugging Face token with write access to `nika-bench`; an interrupted upload resumes when you run the command again.

   ```bash
   hf auth login
   hf upload nika-bench/nika-incident-recordings dataset . --repo-type dataset
   ```

The task lists [`dryrun.yaml`](dryrun.yaml), [`healthy_recording.yaml`](healthy_recording.yaml) and [`isp_recording.yaml`](isp_recording.yaml) are the selection behind the sample. [`figures/make_figures.py`](figures/make_figures.py) redraws the figures on this page from their PowerPoint sources.
