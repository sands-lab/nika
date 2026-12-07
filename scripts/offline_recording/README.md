# Network incident dataset

This dataset lets you train and evaluate models that troubleshoot IP networks from recorded evidence, without running a network yourself. Each **task** is one recording of an emulated IP network. The network runs normally for about two minutes, then a **fault** is introduced, and recording continues for about four more minutes. Healthy tasks follow the same schedule without a fault. Device state, monitoring data, and network-test results are saved as plain files.

The data comes in two forms:

- **Full recordings** (`full/`): everything recorded, from every device of the network. One task holds millions of tokens of text, so use them to build your own inputs or features.
- **Prompts** (`prompts_30k.jsonl`) of at most about 28,500 tokens: each prompt shows a sample of one recording (some devices and some of their views) that, when there is a fault, always contains its evidence. Use them to feed a language model directly. See [Prompts of about 30k tokens](#prompts-of-about-30k-tokens).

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

To fetch only the prompts and not the full recordings, use `--include prompts_30k.jsonl`.

## Dataset layout

```text
dataset/
├── README.md                        this page, with the figures in figures/
├── index.csv                        one row per task: fault type, network, size, times, path
├── prompts_30k.jsonl                all prompts, one example per line, ready for training
└── incidents/<fault_type>/<task_id>/
    ├── answer.json                  the answer, with the fault time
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
        ├── sample_01.txt ... sample_10.txt   the task's prompts, readable
        └── build_checks.jsonl       how each prompt was built; names the faulty device
```

`<fault_type>` is `healthy` for a task without a fault and joins several fault types with `+`. Because the folder path and `index.csv` name the fault type, feed a model the contents of `full/` or `prompts_30k/`, never file paths. Keep `answer.json` and `build_checks.jsonl` out of the model input as well.

Leave out `full/before_fault/` by default: comparing it with the end state makes configuration faults much easier to spot. Include it only when you evaluate diagnosis with a known pre-fault snapshot, and report that choice.

Task IDs such as `dc_clos-0cee4113` name the network, never the fault.

## Explore it in your browser

The dataset explorer shows each task's topology, device state, and charts on a shared time axis, and keeps the answer hidden until you reveal it. Build it with Docker straight from GitHub and point it at the downloaded folder:

```bash
docker build -t nika-dataset-explorer \
    "https://github.com/sands-lab/nika.git#feat/offline-evidence-recorder:scripts/offline_recording/explorer"
docker run --rm -p 8050:8050 -v "$PWD/dataset:/data:ro" nika-dataset-explorer
```

Then open <http://localhost:8050>.

![Dataset explorer: task list, topology graph, timeline with the alert, and per-second traffic rates](explorer/docs/screenshots/overview.png)

## Use the dataset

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

`answer.json` has `is_anomaly`, `fault_category`, and `root_causes`, a list of `fault_type` and `component` pairs (for example `node/client_1_1`); a healthy task has `is_anomaly` set to `false` and an empty list. `fault_injected_at` is the fault time. `oracle_input` holds the inputs of NIKA's reference diagnosis, which the prompt builder uses.

Each Prometheus CSV has a `time` column and one column per device or interface, such as `client_1_1{device=eth0}`. Columns named `*_total` are cumulative counters: to get a rate, subtract consecutive values and divide by the time between them.

> [!IMPORTANT]
> A whole task is too large for a language-model prompt. In the sample, one task holds 5.6 to 30 MB of text (roughly 1.4 to 7.6 million tokens), mostly one-second counters, flow records, and, in programmable-switch networks, per-packet measurements. Select files, downsample the counters, or summarize them before building a prompt, or use the [prompts](#prompts-of-about-30k-tokens) built for this.

## Prompts of about 30k tokens

A prompt does not contain the whole recording. It shows a **sample**: 10 devices with 3 views each, chosen from the task's recording, plus summaries that cover the whole network. When there is a fault, the sample always contains the views that prove it, mixed with views that have nothing to do with it, so a model has to find the evidence the way an engineer would.

![From a recording to a prompt: the full recording on the left, one prompt with 10 sampled devices and 3 views each on the right](figures/sampling.png)

Every prompt has the same four parts:

1. The network description.
2. Network tests over the whole network (ping mesh, web and DNS checks, throughput tests), summarized before and after the alert.
3. 10 devices with 3 views each. A view is one device-state file or a per-device summary of its counters, logs or flows. Every view is cut to a similar size, so no device stands out by the amount of text.
4. The list of fault types and the answer format.

The 10 devices are chosen in three ways:

- **Evidence group**: the views that prove the fault, on the device that holds them, and the same views on 2 peer devices of the same role. They come from NIKA's reference diagnosis of the fault; for a wrong default gateway, for example, these are the PC's routes, neighbors and interfaces.
- **Decoy group**: the evidence pattern of another task, picked at random, placed on other devices and mirrored the same way. It shows what an evidence group looks like when nothing is wrong there.
- **Random devices and views** fill the remaining slots, chosen from the whole recording.

A healthy task gets two decoy groups and no evidence group, so prompts with and without a fault have the same shape and length. Run-specific values (times, ages, IDs, process numbers, MAC addresses, keys and passwords) are masked or replaced with names that are consistent within one prompt.

Each task yields 10 prompts that draw different samples. They share the evidence views, the network description and the network tests, so they are 10 samples of one example, not 10 independent examples. Split training and evaluation data by `task_id`, never by prompt.

The prompts are built with NIKA, in step 4 of [Record more tasks](#record-more-tasks), and stored in the dataset folder: `prompts_30k.jsonl` holds every prompt with its answer, and each task's `prompts_30k/` folder holds readable copies of its prompts, without the answer, and `build_checks.jsonl`, which records how each prompt was built and names the faulty device.

`prompts_30k.jsonl` uses the prompt-completion chat format that Hugging Face TRL reads for supervised fine-tuning and for reinforcement learning:

| Field | Content |
| --- | --- |
| `prompt` | the prompt as one user message |
| `completion` | the reference answer as one assistant message (JSON text) |
| `answer` | the same answer as an object, for reward functions |
| `task_id`, `sample` | the recording and the sample number (1 to 10) |
| `network`, `fault_type` | for grouping; `fault_type` is `healthy` when there is no fault |
| `tokens` | prompt length in `cl100k_base` tokens |

Load it and split by recording, so that no recording appears on both sides:

```python
from datasets import load_dataset

ds = load_dataset("json", data_files="dataset/prompts_30k.jsonl", split="train")
tasks = sorted(set(ds["task_id"]))
test_tasks = set(tasks[::4])  # pick your own; whole tasks only
train = ds.filter(lambda x: x["task_id"] not in test_tasks)
test = ds.filter(lambda x: x["task_id"] in test_tasks)
```

Keep `build_checks.jsonl` out of the model input.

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

Task `dc_clos-366c1886` records the same network without a fault and has the same files, which makes it a useful comparison.

## Networks in the sample

| Task | Network | Fault |
| --- | --- | --- |
| `dc_clos-366c1886` | Data center leaf-spine fabric with BGP | none (healthy) |
| `dc_clos-0cee4113` | Data center leaf-spine fabric with BGP | wrong default gateway on a PC |
| `campus_lan-37b38822` | Campus network with OSPF, DHCP, DNS, web servers and a load balancer | rogue DHCP options point PCs to a wrong DNS server |
| `enterprise_branch-f34d86d9` | Branch offices connected by WireGuard VPN tunnels | wrong VPN peer key |
| `isp_abilene-f4518f14` | Internet-provider backbone modeled on the US Abilene network (IS-IS, SONiC routers) | IS-IS authentication mismatch between two routers |
| `k8s_lab-b7b160ba` | Kubernetes cluster behind a BGP data center network | cluster DNS cut off by a firewall rule |
| `p4_dc_fabric-e5ae4e69` | Data center fabric of programmable (P4) switches | missing forwarding table entry |
| `p4_dc_gateway-289fb50c` | Programmable (P4) gateway with load balancing and packet-level measurements | TCP SYN flood from a client |
| `sdn_l3_clos-3f56d2a0` | Switches programmed by a central controller (OpenFlow, ONOS) | a higher-priority forwarding rule hides the intended one |

---

## Record more tasks

This part is for whoever produces the dataset. Set up [NIKA](../../README.md) first and run the commands from the repository root. A recorder collects the evidence on a fixed schedule in place of a troubleshooting agent; it makes no diagnosis.

1. Choose the networks and faults to record. Each selector is `network:fault[:size]`; use `healthy` as the fault for healthy tasks.

   ```bash
   uv run python scripts/offline_recording/make_cases.py \
       dc_clos:host_incorrect_gateway:s dc_clos:healthy:s -o recording.yaml
   ```

2. Record them. The first variable turns on one-second monitoring.

   ```bash
   NIKA_TELEMETRY_PROFILE=fine uv run nika benchmark run \
       --config recording.yaml --agent recorder --result_dir results/recording -y
   ```

3. Build the dataset folder and draw the topologies. The export also writes the Hugging Face dataset card (`README.md`) and copies the figures it needs.

   ```bash
   uv run python scripts/offline_recording/export_dataset.py results/recording -o dataset
   uv run scripts/offline_recording/topology/draw_topology.py dataset
   ```

4. Build the prompts. They are written into the dataset folder.

   ```bash
   uv run --with tiktoken python scripts/offline_recording/build_prompts.py dataset --samples 10
   ```

5. Publish the folder. You need a Hugging Face token with write access to `nika-bench`; an interrupted upload resumes when you run the command again.

   ```bash
   hf auth login
   hf upload nika-bench/nika-incident-recordings dataset . --repo-type dataset
   ```

The [dry-run task list](dryrun.yaml) is the selection behind the sample. [`figures/make_figures.py`](figures/make_figures.py) redraws the figures on this page from their PowerPoint sources.
