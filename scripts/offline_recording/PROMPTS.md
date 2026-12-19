# How the prompts are built

This page explains how [`build_prompts.py`](build_prompts.py) turns a recorded task into prompts: which devices and views a prompt shows, what decides each choice, and how the builder keeps the answer out of the prompt's shape. Read it to judge the prompts as training or evaluation data, or to build prompts for another token budget. The [dataset README](README.md#prompts-for-language-models) describes what a prompt contains and how to load the prompts.

## Start here: what a prompt is

A **task** is one recording of a network, either with a fault or healthy. A recording is far too large to give to a language model in one piece. So for each task the builder writes 10 **prompts** (set by `--samples`): texts that each show only a small part of the recording, small enough for a model to read.

A prompt has these parts, in this order:

1. **Instructions.** What the model must do: decide whether the network has a fault, and if so, find the faulty part and the fault type.
2. **Network description.** The devices, their roles, and how they are connected.
3. **Time window.** A short note on when the network was observed, relative to the alert.
4. **Network tests.** Results of tests run across the network, such as pings between computers.
5. **Devices.** Up to 10 devices of the network, for example routers or PCs. For each device, the prompt shows 3 **views**. A view is one piece of that device's state, such as its routing table or its list of network connections.
6. **Fault types.** The list of fault types the model may answer with. It is the same list for every network.
7. **Answer format.** The JSON the model must return.

Every part except the devices is the same in all prompts of a task. So the devices are the only part the builder chooses, and the only part it can shrink when a prompt must fit a smaller token budget. The rest of this page is about how it chooses them.

### The terms at a glance

The diagram below shows one prompt of a task with a fault, from the backbone network with BGP. In that task, router `atlam5` announces addresses it does not own. The names A to D are placeholders for other routers of the same network.

```text
PROMPT (one text given to the model; at most 20,000 tokens by default)
│
├── Instructions, network description,  ┐
│   time window, network tests          ├── fixed: the same in every prompt of a task
├── Fault types, answer format          ┘
│
└── DEVICES  (up to 10; each DEVICE shows 3 VIEWS)
    │
    │   DEVICE = one machine of the network (router, PC, server...)
    │   VIEW   = one piece of a device's state (BGP table, routes, interfaces...)
    │
    ├── EVIDENCE GROUP  (only in prompts of a task with a fault)
    │   │
    │   ├── EVIDENCE DEVICES: they hold the views that prove the fault
    │   │   ├── atlam5  [faulty]   views: frr_bgp*, interfaces*, + 1 random
    │   │   ├── atlang             views: frr_bgp*, + 2 random
    │   │   └── washng             views: frr_bgp*, + 2 random
    │   │
    │   └── PEERS: other devices showing the same views
    │       ├── router A           views: frr_bgp, interfaces, + 1 random
    │       └── ...                (up to 2 peers per evidence device)
    │
    ├── DECOY GROUP  (a copy of the evidence group's pattern; nothing is wrong there)
    │   ├── router B               views: frr_bgp, interfaces, + 1 random
    │   ├── router C               views: frr_bgp, + 2 random
    │   ├── router D               views: frr_bgp, + 2 random
    │   └── PEERS of B, C, D       same views again
    │
    └── RANDOM DEVICES  (fill the free slots)
        ├── pc_x                   views: 3 random
        └── ...

    * = EVIDENCE VIEW: a view that proves the fault
        (atlam5's BGP table announces 203.0.115.0/24 as its own)
```

A **healthy** prompt has the same outline, with **two decoy groups** in place of the evidence group and the decoy group:

```text
DEVICES
├── DECOY GROUP 1    (same pattern: routers with frr_bgp, plus peers)
├── DECOY GROUP 2    (same pattern again, on other routers)
└── RANDOM DEVICES
```

The terms, from smallest to largest:

| Term | Meaning |
| --- | --- |
| **View** | One piece of one device's state, for example a BGP table. |
| **Evidence view** | A view that proves the fault. |
| **Device** | One machine of the network. A prompt shows 3 views per device. |
| **Evidence device** | A device that holds evidence views. One of them is the faulty device. |
| **Peer** | A device that shows the same views as an evidence device, so that the view alone does not single out the faulty one. |
| **Group** | Evidence devices or decoy devices, together with their peers. |
| **Evidence group** | The group with the fault. It exists only in prompts of a task with a fault. |
| **Decoy group** | A copy of the evidence pattern on devices where nothing is wrong. |
| **Random devices** | Devices with random views that fill the remaining slots. |
| **Pattern** | Which views go on which kind of device, without the device names. A decoy copies the evidence pattern. |

Peers and decoys hide two different things. Peers hide *which device* in a group is faulty: if only `atlam5` showed a BGP table, a model could pick it without reading the table. Decoys hide *whether there is a fault at all, and in which group*: if the evidence group were the only cluster of routers showing BGP tables, its presence alone would mean "fault". With both, every prompt of this network shows clusters of routers with BGP tables, and the model has to read the tables to find the route `atlam5` announces wrongly.

The decoy devices, the peers and the random devices change from one prompt of a task to the next. The sections below explain each choice in detail.

## How the devices are chosen

A prompt shows up to 10 devices with 3 views each. The devices come in three kinds:

| Kind | What it shows | In a task with a fault | In a healthy task |
| --- | --- | --- | --- |
| **Evidence group** | the views that prove the fault, on the devices that hold them, and the same views on up to 2 peer devices each | 1 | none |
| **Decoy group** | the same kind of pattern on devices with nothing wrong, mirrored on peers the same way | 1 | 2 |
| **Random devices** | random views of other devices | the remaining slots | the remaining slots |

Groups take at most 7 of the 10 devices, so a full-size prompt always has random devices too. A group device also gets random views for the slots its group views leave free. In networks with a central controller, each controller that alone holds a kind of view appears in every prompt with one of those views, and counts toward the 7 group devices.

### Evidence views

Each fault type in NIKA comes with a reference diagnosis, written by its developers: the commands an engineer would run, on which devices, to confirm this fault, with the commands that prove it marked as evidence. The builder takes those evidence commands for the injected fault and matches each one to the recorded view that holds its output. For example, `ip route` matches the `routes` view and `wg show` the `wireguard` view. Commands of a router's own CLI match that router's views: on Nokia SR Linux routers, an IS-IS configuration command matches `srl_config`. The faulty device also gets the same kinds of view, and each device keeps at most 3 of them.

For example:

| Task | Fault | Evidence views |
| --- | --- | --- |
| `dc_clos-0cee4113` | wrong default gateway on a PC | `client_1_1`: routes, neighbors, interfaces |
| `isp_abilene-da4e0cf1` | BGP hijack by router `atlam5` | `atlam5`: frr_bgp, interfaces; `atlang` and `washng`: frr_bgp |

The evidence views depend only on the fault, the network, and how the fault was injected, so they are the same in all prompts of a task. Each task's `answer.json` lists them as `evidence_views`. No model or agent run is involved; in particular, the agent trajectories NIKA publishes on Hugging Face are not used.

### Peers

A view that appears on one device only would point at that device. So each evidence device's views are also shown on up to 2 **peer** devices. Candidates are the devices that have at least one of those views; the builder prefers devices with the same role as the evidence device (the `role` in `task.json`, such as host, router or controller), then devices that have more of the views, and picks at random among equally good ones. A peer shows the views it has. Peers are not chosen by their place in the topology, so a peer can sit anywhere in the network.

### Decoys

Peers alone would still make the evidence group the only group of mirrored devices in a prompt. A decoy group looks the same but has nothing wrong in it. It copies the evidence pattern of a fault, meaning the views of each evidence device, and places each part on the free device that has the most of those views, preferring the evidence device's role among equals. Then it adds peers.

Decoys copy the faults recorded in the same **deployment**: the same network with the same devices and capabilities. For example, the backbone network with FRRouting routers and the same backbone with SONiC routers are two deployments. When a deployment has several tasks with a fault in the dataset, each decoy picks one of their patterns, so a fault with more tasks is copied more often. When it has only one, every decoy copies that task's pattern, also in that task's own prompts, on other devices. In the dataset, most networks have several faults, so their decoys mix those faults' patterns. A deployment with no fault in the dataset borrows the patterns of all faults, and the builder reports it.

### When only one group fits

A decoy needs free devices that have the pattern's views. When a pattern does not fit, the decoy tries the patterns of the network's other faults. When none fits, because the network has too few such devices or the token budget is too small, a prompt with a fault shows the evidence group alone and a healthy prompt one decoy group. The two kinds of prompt still look alike, but in a prompt with a fault the only group contains the faulty device, so the prompt's shape narrows the fault down to a few devices.

The builder warns about it per task, for example `only 0 decoy group(s) fit (budget too small)`, and each prompt's `decoys_fitted` records it. The prompts are written anyway, so that every network and fault stays in the set. When you need the full difficulty, leave out every task of the networks the warning names, both those with a fault and the healthy ones, or choose a larger budget. In the dataset at 20,000 tokens, this happens in 1 of the 2,260 prompts, a prompt of the BGP hijack task on the Abilene backbone.

## What is fixed and what changes between samples

Each task has 10 prompts, or as many as `--samples` sets. They differ only in what is drawn at random:

| Same in every prompt of a task | Drawn again for each prompt |
| --- | --- |
| the evidence views | the peers |
| the network description, network tests, and fault types | the decoy pattern and its devices |
| the controllers whose views exist nowhere else | which of those views each controller shows |
| | the random devices and the random views of every device |
| | the order of devices and views |

The random draws are seeded by the task and the sample number, so running the builder again with the same `--seed` (default 0) gives the same prompts.

## How the answer is kept out of the prompt's shape

A model should have to read the evidence. These choices keep the shape of a prompt, as opposed to its content, from pointing at the answer:

- Every device shows the same number of views, and the views are cut to a similar size, so no device stands out by its amount of text.
- Peers and decoys make the evidence look like other groups in the prompt, and healthy prompts have the same number of groups as prompts with a fault (see [When only one group fits](#when-only-one-group-fits) for the exception).
- Every device sends its logs to the collector, so when a network's recordings contain any log lines, every device of that network can show a `syslog` view. A device that logged nothing shows `(no log lines from this device during the recording)`. Otherwise, a fault that writes log lines would be the only reason a `syslog` view appears.
- Decoys come from the same deployment, so each kind of view and each device role appears about as often in prompts with a fault as in healthy prompts of that network.

The builder checks the last point. For each deployment, it draws 200 more device selections per task, without writing them, and compares how often each kind of view and each device role appears with and without a fault. It marks a gap of 0.15 or more with `FLAG`; with 200 draws per task, chance alone rarely produces a gap that large. In the dataset at 20,000 tokens, nothing is flagged.

## Build prompts for another token budget

Build the prompts as the [dataset README](README.md#build-prompts-for-another-token-budget) describes. Each prompt uses at most 95% of the budget in `cl100k_base` tokens, which leaves room for other tokenizers.

Views shrink until the evidence views reach 2,500 characters; a cut view keeps its start. Below that, a smaller budget shows fewer devices, each still with 3 views of similar size. Random devices leave first, then one decoy group (its peers first), and last the peers of the remaining group. The command prints, per task, the token range, whether the evidence is present, and how many devices and decoy groups the prompts kept. When a decoy group no longer fits, it warns as described in [When only one group fits](#when-only-one-group-fits).

## Check what a prompt holds

Each task's `prompts_<budget>/build_checks.jsonl` has one line per prompt. It names the faulty device, so keep it out of the model input. The fields you are most likely to need:

| Field | Content |
| --- | --- |
| `views`, `roles` | each device shown, with its views and its role |
| `proof_views`, `proof_present` | the evidence views, and whether all of them are in the prompt |
| `decoys_fitted` | decoy groups in the prompt: normally 1 with a fault and 2 without, fewer when the budget or the network does not allow more |
| `first_group_peers` | peers kept of those placed for the evidence group (or the first decoy group in a healthy task) |
| `evidence_intact` | whether the evidence views kept at least 2,500 characters each |
| `most_views_guess_acc`, `most_chars_guess_acc`, `repeated_view_guess_acc`, `random_guess_acc` | how often guessing the device with the most views, the most text, or the most repeated view would find the faulty device, compared with a random guess |
