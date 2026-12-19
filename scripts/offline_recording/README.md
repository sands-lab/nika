# Network incident dataset

This dataset lets you train and evaluate models that troubleshoot IP networks from recorded evidence, without running a network yourself. Each **task** is one recording of an emulated IP network. The network runs normally for two to three minutes, then a **fault** is introduced, and recording continues for four to six and a half minutes. Healthy tasks follow the same schedule without a fault. Device state, monitoring data, and network-test results are saved as plain files.

The data comes in two forms:

- **Full recordings**: everything recorded, from every device of the network. One task holds millions of tokens of text, so use them to build your own inputs or features.
- **Prompts** of at most 20,000 tokens, ready for a language model: each prompt shows a sample of one recording, a subset of its devices, that always contains the evidence of the fault when there is one. Each task has 10 prompts with different samples, and every task belongs to the training or the test split. You can build prompts for another budget with one command. See [Prompts for language models](#prompts-for-language-models).

A model reads a task's evidence and answers three questions; each task's `answer.json` holds the reference answers:

1. Is something wrong? (yes/no)
2. Where is the fault? (a device, an interface, or a link)
3. What kind of fault is it? (for example, a wrong default gateway)

![Overview: an emulated network, three kinds of evidence, one folder per task](figures/overview.png)

## What is recorded

The networks are built from real routing and server software: Linux hosts, routers running FRRouting, SONiC or Nokia SR Linux, DNS, DHCP and web servers, programmable switches, and Kubernetes clusters. The Internet-provider backbones use topologies from [SNDlib](https://sndlib.put.poznan.pl/), a public library of telecommunication networks. The networks carry realistic background traffic, such as users browsing web servers.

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

To fetch only the prompts, without the full recordings, use `--include prompts_20k.jsonl` instead.

## Dataset layout

```text
dataset/
├── README.md                        this page, with the figures in figures/
├── index.csv                        one row per task: fault type, network, size, times, path, train or test split
├── fault_types.json                 the 104 fault types every prompt lists, with a one-sentence description each (the same list under every network)
├── prompts_20k.jsonl                all prompts with their answers, one per line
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
    └── prompts_20k/
        ├── sample_01.txt ... sample_10.txt   the task's 10 prompts as plain text, without the answer
        └── build_checks.jsonl       how each prompt was built; names the faulty device
```

`<fault_type>` is `healthy` for a task without a fault; a task with several faults would join their types with `+` (no task in this release has several faults). Task IDs such as `dc_clos-0cee4113` name the network, never the fault.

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

Each Prometheus CSV has a `time` column and one column per device or interface, such as `client_1_1{device=eth0}`. Columns named `*_total` are cumulative counters: to get a rate, subtract consecutive values and divide by the time between them. A file with only the `time` header means that no device reported that metric during the task; it exists so that every task of a network has the same files.

> [!IMPORTANT]
> A whole task is too large for a language-model prompt. One task holds 7.0 to 34.7 MB of text (roughly 1.8 to 8.7 million tokens), mostly one-second counters, flow records, and, in programmable-switch networks, per-packet measurements. Select files, downsample the counters, or summarize them before building a prompt, or use the [prompts](#prompts-for-language-models) built for this.

## Prompts for language models

A whole recording does not fit in a prompt, so each prompt shows a **sample** of it: up to 10 devices with 3 **views** each, plus summaries that cover the whole network. Prompts show 4 to 10 devices, 9 on average; smaller networks and long views leave fewer. A view is one device-state file, such as the routing table, or a summary of one device's counters, logs or flows. When there is a fault, the sample always contains the views that prove it, mixed with views that have nothing to do with it, so a model has to find the evidence the way an engineer would.

![From a recording to a prompt: the full recording on the left, one prompt with 10 sampled devices and 3 views each on the right](figures/sampling.png)

Every prompt has the same parts, listed in [How the prompts are built](PROMPTS.md#start-here-what-a-prompt-is): instructions, the network description, network tests over the whole network summarized before and after the alert, the sampled devices, the fault types, and the answer format. Every view is cut to a similar size, so no device stands out by the amount of text. Each prompt lists the same 104 fault types; 22 of them occur in the dataset.

The devices are chosen so that a model has to read the evidence:

- **Evidence group**: the views that prove the fault, taken from NIKA's reference diagnosis of that fault, and the same views on up to 2 peer devices. For a wrong default gateway, for example, the PC's routes, neighbors and interfaces.
- **Decoy groups**: the evidence pattern of a fault recorded in the same network, placed on devices with nothing wrong and mirrored the same way. A prompt with a fault has one and a healthy prompt two, when the network has room for them.
- **Random devices and views** fill the remaining slots.

Run-specific values (times, ages, IDs, process numbers, MAC addresses, keys and passwords) are masked or replaced with names that are consistent within one prompt. [How the prompts are built](PROMPTS.md) explains each choice, what changes between the prompts of a task, and how the builder checks that the prompt's shape does not give the answer away.

Each task yields 10 prompts that draw different samples. They share the evidence views, the network description and the network tests, so they are 10 samples of one example, not 10 independent examples. Split training and evaluation data by task, never by prompt; the dataset's own split below does this.

`prompts_20k.jsonl` uses the prompt-completion chat format that Hugging Face TRL reads for supervised fine-tuning and for reinforcement learning:

| Field | Content |
| --- | --- |
| `prompt` | the prompt as one user message |
| `completion` | the reference answer as one assistant message (JSON text) |
| `answer` | the same answer as an object, for reward functions: `is_anomaly` and `root_causes` with `resource_id` and `fault_type` |
| `id`, `task_id`, `sample` | the prompt, its task and the sample number (1 to 10) |
| `split` | `train` or `test`, the same for all prompts of a task |
| `network`, `fault_type` | for grouping; `fault_type` is `healthy` when there is no fault |
| `tokens` | prompt length in `cl100k_base` tokens |

Load it with Hugging Face `datasets` and take the two splits:

```python
from datasets import load_dataset

ds = load_dataset("json", data_files="dataset/prompts_20k.jsonl", split="train")
train = ds.filter(lambda x: x["split"] == "train")
test = ds.filter(lambda x: x["split"] == "test")
```

### Training and test split

Every task is in one split, given by the `split` column of `index.csv` and the `split` field of every prompt: 163 tasks (1,630 prompts) for training and 63 tasks (630 prompts) for testing. The split keeps together what would otherwise leak from training into testing:

- All prompts of a task are in the same split.
- Recordings of the same fault on the same device are near-duplicates, so they are in the same split too.

Within each network deployment (network and router software) and fault type, a quarter of the injection targets, rounded, go to test with all their recordings, and so does a quarter of each deployment's healthy tasks. A fault recorded on only one or two targets stays in training, so 8 fault types appear only there: `bgp_hijacking`, `dhcp_spoofed_dns`, `dns_service_down`, `flow_rule_shadowing`, `k8s_coredns_isolated`, `p4_table_entry_missing`, `tcp_syn_flood_attack` and `wireguard_peer_key_misconfiguration`. The split is chosen by hash, so exporting the same recordings again gives the same split.

Training has 128 tasks with a fault and 35 healthy tasks; test has 53 and 10. Answering "fault" for every test task would therefore detect correctly 84% of the time, so report detection with a measure that accounts for this imbalance. Every fault type in test also appears in training, and test has no healthy task of the Abilene or Kubernetes networks.

### Build prompts for another token budget

The published prompts are at most 20,000 tokens long. For a model with another context window, build your own set from the downloaded dataset with the full recordings. You need [uv](https://docs.astral.sh/uv/) and two scripts from this folder, [`build_prompts.py`](build_prompts.py) and [`prompt_text.py`](prompt_text.py), saved next to each other; NIKA is not needed. For example, for prompts of at most 16,000 tokens:

```bash
uv run --with tiktoken python build_prompts.py dataset --max-tokens 16000
```

The command writes `prompts_16k.jsonl` and `prompts_16k/` folders next to the published prompts, with the same split. At small budgets some networks no longer fit a decoy group, which makes their tasks easier; the command warns about it. See [Build prompts for another token budget](PROMPTS.md#build-prompts-for-another-token-budget) for how prompts shrink and [When only one group fits](PROMPTS.md#when-only-one-group-fits) for what the warning means.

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

Task `dc_clos-366c1886` records the same network without a fault and has the same files, which makes it a useful comparison. Every network in the dataset has such healthy tasks.

## Networks and faults

The dataset holds 226 tasks: 181 with a fault, of 22 fault types, and 45 healthy, on 12 networks. The Abilene backbone is recorded with two kinds of routers, so it has two rows, both with `network` value `isp_abilene`. Each fault type is a NIKA identifier; `fault_types.json` describes each in one sentence. The number after a fault type is its number of tasks; each task injects the fault on a different device where possible.

| `network` | Network | Routers or switches | Faults (tasks) | Healthy tasks |
| --- | --- | --- | --- | --- |
| `dc_clos` | Data center leaf-spine fabric (BGP) | FRRouting | `host_incorrect_gateway` (7), `host_incorrect_dns` (6), `dns_service_down` (1) | 4 |
| `campus_lan` | Campus network with DHCP, DNS, web servers and a load balancer (OSPF) | FRRouting | `ospf_acl_block` (6), `routing_service_down` (6), `dhcp_spoofed_dns` (1) | 4 |
| `enterprise_branch` | Branch offices connected by VPN tunnels (WireGuard, BGP) | FRRouting | `arp_acl_block` (6), `routing_service_down` (6), `host_static_blackhole` (4), `link_detach` (3), `wireguard_peer_key_misconfiguration` (1) | 4 |
| `isp_polska` | Internet-provider backbone, SNDlib `polska`, 12 routers (IS-IS) | FRRouting | `icmp_acl_block`, `isis_authentication_mismatch`, `isis_circuit_level_mismatch`, `isis_metric_style_mismatch`, `link_detach` (6 each) | 5 |
| `isp_atlanta` | Internet-provider backbone, SNDlib `atlanta`, 15 routers (IS-IS) | SONiC | `icmp_acl_block`, `isis_authentication_mismatch`, `isis_circuit_level_mismatch`, `isis_metric_style_mismatch`, `routing_service_down` (6 each) | 5 |
| `isp_pdh` | Internet-provider backbone, SNDlib `pdh`, 11 densely connected routers (IS-IS) | Nokia SR Linux | `isis_circuit_level_mismatch` (7), `icmp_acl_block` (6), `isis_authentication_mismatch` (6) | 4 |
| `isp_nobel-germany` | Internet-provider backbone, SNDlib `nobel-germany`, 17 routers (OSPF) | FRRouting | `icmp_acl_block` (6), `ospf_acl_block` (6), `routing_service_down` (6), `link_detach` (5) | 4 |
| `isp_abilene` | Internet-provider backbone modeled on the US Abilene network, 12 routers (IS-IS, BGP) | FRRouting | `bgp_hijacking` (1) | 1 |
| `isp_abilene` | The same Abilene backbone (IS-IS) | SONiC | `isis_authentication_mismatch` (1) | 1 |
| `k8s_lab` | Kubernetes cluster behind a data center network (BGP) | FRRouting | `k8s_coredns_isolated` (1) | 1 |
| `p4_dc_fabric` | Data center fabric of programmable switches (P4) | P4 software switches | `http_acl_block` (6), `bmv2_switch_down` (4), `p4_table_entry_missing` (1) | 4 |
| `p4_dc_gateway` | Programmable gateway with load balancing and packet-level measurements (P4) | P4 software switches | `tcp_syn_flood_attack` (7) | 4 |
| `sdn_l3_clos` | Switches programmed by a central controller (OpenFlow, ONOS) | Open vSwitch | `link_detach` (6), `flow_rule_loop` (4), `flow_rule_shadowing` (1) | 4 |

---

## Record more tasks

This part is for whoever produces the dataset. Set up [NIKA](../../README.md) first and run the commands from the repository root. A recorder collects the evidence on a fixed schedule in place of a troubleshooting agent; it makes no diagnosis.

1. Choose the networks and faults to record. Each selector is `network:fault[:size[:index]]`; use `healthy` as the fault for healthy tasks, and `index` to pick another injection target. `--device-profile` selects the router software (`frr`, `sonic`, `nokia_srlinux`) for every selector of the call.

   ```bash
   uv run python scripts/offline_recording/make_cases.py \
       dc_clos:host_incorrect_gateway:s dc_clos:healthy:s -o recording.yaml
   ```

2. Record them. `NIKA_TELEMETRY_PROFILE=fine` turns on one-second monitoring, and `--continue-on-error` keeps a run going when one network fails to start.

   ```bash
   NIKA_TELEMETRY_PROFILE=fine uv run nika benchmark run \
       --config recording.yaml --agent recorder --result_dir results/recording --continue-on-error -y
   ```

   One run records each case once. To record the same case again, such as several healthy tasks of one network, run it into another result folder. Several runs can record in parallel, but networks on Containerlab (SONiC, SR Linux) should run one at a time.

3. Build the dataset folder and draw the topologies. Result folders given normally replace a trial recorded under the same name in an earlier folder; folders after `--keep-repeats` add every trial, for repeated cases.

   ```bash
   uv run python scripts/offline_recording/export_dataset.py results/recording \
       --keep-repeats results/recording-repeats -o dataset
   uv run scripts/offline_recording/topology/draw_topology.py dataset
   ```

   The export also writes the Hugging Face dataset card (`README.md`) with its figures, the train/test split, and the evidence views and fault types that prompt building needs, so that users can build prompts without NIKA. It skips, with a message, any task whose scheduled fault was never confirmed during the recording or whose evidence views hold only a recorder timeout, and it gives every task of a network the same metric files.

4. Build the prompts. They are written into the dataset folder; `--max-tokens` sets another budget (default 20000). Before publishing, read the command's warnings and its balance check: for each network, for each deployment (network and router software), it compares how often each kind of view and each device role appears in prompts with and without a fault, and marks a gap of 0.15 or more with `FLAG`. A flagged view kind can give the answer away without any reading of the evidence.

   ```bash
   uv run --with tiktoken python scripts/offline_recording/build_prompts.py dataset
   ```

   When you add networks or faults, check them with the [dataset extension checklist](.agents/skills/offline-dataset-extension/SKILL.md), a guide written for coding agents: it lists what to verify, such as that the line proving each fault survives in the prompts, and what to change when a check fails.

5. Publish the folder. You need a Hugging Face token with write access to `nika-bench`; an interrupted upload resumes when you run the command again.

   ```bash
   hf auth login
   hf upload nika-bench/nika-incident-recordings dataset . --repo-type dataset
   ```

The task lists [`dryrun.yaml`](dryrun.yaml), [`healthy_recording.yaml`](healthy_recording.yaml) and [`isp_recording.yaml`](isp_recording.yaml) recorded the first tasks of the dataset; [`cases_20k/`](cases_20k/README.md) holds the cases added for the 20,000-token prompts and the recordings left out. [`figures/make_figures.py`](figures/make_figures.py) redraws the figures on this page from their PowerPoint sources.
