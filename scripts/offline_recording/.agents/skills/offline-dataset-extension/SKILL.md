---
name: offline-dataset-extension
description: Write and follow a check spec that decides whether the offline dataset's prompt builder (scripts/offline_recording/build_prompts.py) must change after new tasks are recorded with the offline recorder. Use when new networks, faults, or topology sizes are added to the offline incident dataset, before publishing its prompts.
---

# Check the prompt builder after adding tasks

The prompt builder has no per-network or per-fault code, so new tasks usually need no change. Some new tasks do break its assumptions, though, and most of those breaks are silent: a prompt can lose its evidence and the build still succeeds. This skill turns a batch of new tasks into a written **spec**: a list of checks, each with a command, a pass criterion, the result, and the adjustment a failure calls for. You then run the spec and report.

Read [How the prompts are built](../../../PROMPTS.md) first. It defines the terms used here: view, evidence view, evidence group, peer, decoy group, deployment, budget.

## Rules

- Never write into a published dataset or into another worktree. Export the old and new recordings together into a new folder under `results/`.
- Do not change `build_prompts.py` because a check fails. Report the failure and the proposed adjustment, and let the owner decide: several adjustments change what a model sees (see [Adjustments](#adjustments)).
- Keep adjustments generic. Follow the repository's [development rules](../../../../../AGENTS.md#development-rules): no branches on network or fault names in the builder.
- If you record tasks yourself, follow the repository's testing and operational safety rules, and close your NIKA sessions.

## 1. Write the spec

Create `results/specs/<YYYYMMDD>_<batch>.md`. It stays out of git and out of the dataset folder. Fill in this template; every check in section 3 gets a row, including the ones that pass.

```markdown
# Prompt builder check: <batch>

Recordings: <result folders, old and new>
Dataset: results/<dataset folder>
Previous index: <path to the old index.csv>
Budgets: 30000, <others>
New deployments: <network (capabilities), from the check report>
New faults: <fault type: task id>

| Check | Command | Pass when | Result | Verdict | Adjustment |
| --- | --- | --- | --- | --- | --- |
| C1 Coverage | ... | ... | ... | pass/fail/owner decision | ... |

## Proof lines
| Fault type | Regex | How it was chosen |

## Decisions for the owner
- ...
```

## 2. Build the dataset to check

From the repository root, with the NIKA environment:

```bash
uv run python scripts/offline_recording/export_dataset.py <old result folders> <new result folders> -o results/<dataset>
uv run scripts/offline_recording/topology/draw_topology.py results/<dataset>
uv run python scripts/offline_recording/inspect_dataset.py results/<dataset>
uv run --with tiktoken python scripts/offline_recording/build_prompts.py results/<dataset> > results/specs/<batch>_30k.log
uv run --with tiktoken python scripts/offline_recording/build_prompts.py results/<dataset> --max-tokens 16000 > results/specs/<batch>_16k.log
```

Add every budget that will be published. Then collect the facts for the checks with this skill's [`check_dataset.py`](check_dataset.py):

```bash
uv run --with tiktoken python scripts/offline_recording/.agents/skills/offline-dataset-extension/check_dataset.py \
    results/<dataset> --baseline <old index.csv> --oracle \
    --proof '<fault_type>=<regex>' ... > results/specs/<batch>_report.md
```

`--oracle` needs NIKA. `--proof` needs the proof regexes from check C5; run the script once without them, choose the regexes, then run it again with them.

## 3. Checks

| Check | How | Pass when | If it fails |
| --- | --- | --- | --- |
| **C1 Coverage** | report, *Deployments* | every deployment has at least one task with a fault and one healthy task | record the missing tasks. A deployment without healthy tasks cannot be balanced; one without a fault borrows decoys from all networks. Not a script change. |
| **C2 File sets** | `inspect_dataset.py` output | "file sets identical within each deployment", and no failed commands in new tasks | recorder or export problem. Not a builder change. |
| **C3 Evidence views** | report, *Evidence views* and *Evidence commands* | every task with a fault has evidence views, and every evidence command that reads device state maps to a recorded view | see *Unmapped command* and *Evidence not recorded* in [Adjustments](#adjustments). Commands that test the network instead of reading state (`ping`, `tcpdump`, `dig`, `curl`, `echo` placeholders) map to no view by design; network-wide tests cover them. |
| **C4 Fault-type list** | report, *Evidence views*, column *Problem* | each task's fault type is listed for its network | the export ran with a NIKA version that lacks the fault. Re-export with the version that recorded the tasks. |
| **C5 Proof line** | report, *Proof lines* | the proof is in every prompt of the task at every budget ("In its prompts" 10/10), and "kept from" is at most 2,500 characters | see *Proof cut* in [Adjustments](#adjustments). If the regex also matches healthy prompts, it only finds the right part of the view; read one prompt with the fault and confirm the faulty value is visible there. |
| **C6 Prompt sizes** | report, *Prompts* | max tokens at most 95% of each budget; evidence present and intact in every prompt with a fault | a builder bug. Report it with the task and sample. |
| **C7 Decoys** | build log, `WARNING` lines; report, column *Decoys* | no warning; or each warning is explained and listed in the spec | see *No decoy fits* in [Adjustments](#adjustments). |
| **C8 Balance** | build log, lines marked `FLAG` | no flag; or each flag is explained | compare the flagged view between a task with a fault and a healthy task of that deployment. A view that exists only because the fault writes data, such as syslog lines, is content: list it. Any other flag is structural: report it as a builder problem. |
| **C9 Size guesses** | report, *Most-chars guess vs random* | at most about 0.1 above random for every task with a fault | the evidence device stands out by its amount of text. Known in the sample for campus (30k and 16k), Kubernetes and the programmable gateway (16k). List new cases for the owner. |
| **C10 Several faults** | report, *Problem* "several fault types in one task" | no such task, or one prompt read by hand shows every fault's evidence | report what is missing. |
| **C11 Without NIKA** | copy `build_prompts.py` and `prompt_text.py` to a temporary folder; run them with `uv run --no-project --with tiktoken python build_prompts.py <copy of the dataset> --max-tokens 16000`; compare the samples with the ones built in step 2 | identical prompts | the export did not store something the builder needs (evidence views or `fault_types.json`). |
| **C12 Docs** | read [PROMPTS.md](../../../PROMPTS.md) and the dataset [README](../../../README.md) | statements about the sample (networks named in warnings, flagged views, task counts, the network table) still hold | update them with the nika-audience-readme and nika-docs skills. |

To choose a proof regex (C5), compare the evidence view of the task with a fault and the same view in a healthy task of the same deployment, and pick the line that differs because of the fault. Match masked values by their mask, such as `KEY_` or `SECRET_`. The report searches the regex on the evidence devices whose views contain it, only on the faulty device when it is one of them, and on the same devices in healthy prompts. Some faults have no distinctive line: a wrong key (the VPN fault) or a missing table entry (the P4 fabric fault). Their regex points at the part of the view to read, and it matches healthy prompts too. The current sample's regexes, for reference:

| Fault type | Regex |
| --- | --- |
| host_incorrect_gateway | `default via 10\.0\.1\.254` |
| dhcp_spoofed_dns | `10\.200\.0\.12` |
| wireguard_peer_key_misconfiguration | `peer: KEY_` |
| isis_authentication_mismatch | `isis password md5 SECRET_` |
| k8s_coredns_isolated | `--dport 53 -j DROP` |
| p4_table_entry_missing | `ipv4_lpm` |
| tcp_syn_flood_attack | `latency-probe -S\|SYN-RECV` |
| flow_rule_shadowing | `priority=42000.*drop` |
| bgp_hijacking | `203\.0\.115\.0/24\s+0\.0\.0\.0` |

## Adjustments

| Finding | Adjustment | Owner decision needed |
| --- | --- | --- |
| **Unmapped command**: an evidence command reads device state, the recorder captures that state, but no pattern in `COMMAND_VIEWS` matches it | add a pattern to `COMMAND_VIEWS` in `build_prompts.py` (or `TOOL_VIEWS` / `CONTROLLER_FILES` for controller tools), re-export, rebuild | no |
| **Evidence not recorded**: the state the command reads is not among the recorded views | change the recorder to capture it; record the tasks again | yes |
| **Proof cut**: "kept from" is above 2,500 characters | raise `MIN_GROUP_CHARS`, which makes every prompt keep longer views and fit fewer devices; or keep views long enough per task (not implemented) | yes |
| **No decoy fits, pattern fits once**: the network has too few devices with the evidence views | accept and document; prompts with a fault then show only the evidence group | yes |
| **No decoy fits, budget too small** | accept and document, choose a larger budget, or shrink the fixed part of the prompt (for example list only the faults possible in that network) | yes |
| **Structural balance flag** | find the cause in decoy or peer placement (`realize`, `mirror`, `select`) and propose a generic fix | yes |

## 4. Report

Finish the spec: a verdict for every check, the adjustments that need no decision (ready to implement), and the decisions for the owner, each with the tasks it affects and what changes in the prompts. Send the owner the spec path and a short summary.

Known outcomes in the 20k dataset (226 tasks), which are not new failures: at 20,000 tokens, 1 of 2,260 prompts has no decoy (the Abilene BGP hijack, budget too small) and no view kind or role is flagged. The proofs closest to the 2,500-character floor are the BGP hijack (kept from 2,500), `flow_rule_shadowing` (2,400) and `flow_rule_loop` (2,200). The interface list of VPN hub routers (`hq_edge`, `dc2_edge`) needs 2,800–3,100 characters, so `link_detach` on those routers cannot be shown and was left out. `receiver_resource_contention` starves the target so that its evidence views time out; the export skips such tasks. `dns_service_down` on `dc_clos` can target web servers that run no DNS server, which makes the task unsolvable.
