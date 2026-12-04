# Direct configuration generation and NetDojo

This experiment compares NetDojo with direct configuration generation by Claude Opus 5.5 and GPT-6.1-sol. It uses the same authored requirements, topology, platform assignment, and native verifier for each system in a variant.

```sh
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.run dry-run --output runs/config-synthesis-dry-run
```

Use a new output directory for each invocation. The dry run saves 12 `spec.json` files, writes a `prompt.json` for each variant that resolves against its environment, and records availability in `inventory.json`. It requires the router-vendor pilot manifest at `runs/wp2/configs/pilot-candidate.yaml`. Use `--wp2-manifest` to supply a copy. The ISP variants use the manifest's small `isp_dfn-bwin` topology and backend with OSPF and eBGP across all three platforms. The Clos variants use the registered small three-tier topology and the first leaf's uplink to the first spine for the outage. Clos requirements cover eBGP sessions, endpoint reachability, isolation, and failover. RouterOS installs a single best BGP path, so the shared Clos contract does not require BGP ECMP.

## Pilot and full comparison

The live comparison requires Docker, the local network images, and the `nika/netcomplete:experiment` image. Set `nika.lab.deploy_attempts` to `1` so each deployment attempt passes through the experiment's memory check. Lab receipts record the local image IDs.

The default provider mode uses the locally signed-in Claude Code and Codex CLIs. Codex uses a temporary copy of the subscription login from `~/.codex/auth.json` alongside `config.toml` and ignores the copied settings for the generation call.

The preflight sends one JSON echo to each model.

```sh
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.run preflight
```

For direct API access, add `--provider-mode api` and set `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`. The runner accepts compatible endpoints through `ANTHROPIC_BASE_URL` and `OPENAI_BASE_URL`.

```sh
root=runs/llm-config-synthesis
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.run live --variant campus-frr --output "$root/pilot"
```

Review the three systems' `round-0/result.json` files, subsequent repair rounds, and `summary.csv` before starting the full matrix. Check for complete L1, L2, L3, and Batfish receipts on Campus FRR. The table records measurement failures and infrastructure errors separately.

```sh
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.run live --output "$root/full"
```

The full command writes explicit unsupported rows from the inventory and evaluates the available systems. The runner retains prompts, provider responses, router configurations, startup logs, runtime reports, Batfish reports, and the CSV and Markdown summaries by system and round.

## What each round measures

The round-zero prompt specifies topology, interface addressing, vendor ports, output filenames, and authored requirements for healthy and failover states. For a given variant, both models receive the same prompt. NIKA provides Linux startup and host configuration for all systems. Enterprise prompts also specify fixed tunnel addresses, peer ASNs, and LAN VRF membership. RouterOS candidates refer to lab WireGuard keys by token. The runner substitutes the keys locally before deployment. The prompt omits verifier IDs, solver inputs, control mutations, and generated configuration text. NetDojo applies NetComplete where the specimen declares a completion sketch, then renders configurations with netlab or the NIKA native renderer. The dry-run inventory records the selected backend for each variant.

L1 checks startup and configuration acceptance. L2 runs the declared positive ICMP reachability probes in the healthy state. L3 independently checks the full healthy and failover requirements on live routers, then checks healthy requirements again after each link recovery. Batfish checks the supported static requirements for FRR and IOS XR. Its receipts mark flow predicates unsupported when the snapshot omits an endpoint. For a model with a measured L1 or L2 failure, the next request adds router startup errors and failed ping pairs to the conversation. The model gets up to two repair rounds. L3 and Batfish results stay in the experiment receipts.

The dry run checks prompt binding and rendering capability. Live runs exercise router startup, convergence, and the verifiers.

## V2 full-feedback comparison

Run the v2 commands from the same checkout. V2 keeps the v1 receipts in `archive/v1-2round-reachability/` under the experiment root. The comparison reuses an archived model Round 0 when its prompt matches byte-for-byte. Campus runs again with explicit per-link OSPF areas.

```sh
root=runs/llm-config-synthesis
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.v2 prepare --output "$root/full"
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.v2 baseline --output "$root/full"
uv run --group labs --extra batfish --extra netlab python -m experiment.llm_config_comparison.v2 compare --output "$root/full"
```

The runner checks available memory before deployment and admits large environments one at a time. Each environment has separate Docker identifiers, and each Batfish snapshot has a separate namespace.

The baseline must pass startup, reachability, and every live intent, plus supported Batfish checks. Use `baseline --retry-failed-baseline` to retain earlier attempts and rerun failed baselines. `--variant` accepts one or more repeated selectors. Comparison runs the small multi-vendor variants first, then small protocol and SR Linux variants, then Medium and Large FRR. It starts a model only for a baseline that passed.

Claude Code and Codex edit files in an isolated Bubblewrap workspace with the prompt, the latest feedback on repair rounds, and a persistent set of per-device candidate configs. The CLI session starts fresh each round. Each model gets one initial attempt and up to eight repairs. A repair receives the failed startup, reachability, intent, and supported static evidence from the previous round. A candidate stops after every live check passes, regardless of the static result.

`summary.csv` contains one row per recorded round, with placeholders for gated or pending pairs. `trajectories.json` keeps the rounds, predicate status maps, and paths to the receipts. Predicate differences use stable state and predicate IDs. The failover category includes outage and recovery checks in addition to their property categories. Timing for reused receipts can be absent.
