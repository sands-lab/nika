---
scope:
  - src/nika/workflows/validation/**
  - src/nika/net_env/routing_checks.py
  - src/nika/net_env/srl_validation.py
  - src/nika/net_env/isp/validation/**
tests:
  - tests/nika/validation/test_benchmark_routing.py
  - tests/nika/validation/test_srl_isp_design.py
  - tests/nika/net_env/test_rendered_configs.py
status: implemented
---

# Specification-driven environment verification

NIKA verifies that a constructed network environment satisfies its original behavior specification across routing synthesis, device configuration rendering, static analysis, and native execution. Expected behavior always comes from the original design specification, never from an earlier tool's generated output.

Synthesis and formal-validation experiments are opt-in during environment development (using the separate `experiment` branch for research scripts). During normal benchmark startup, FRR and IOS XR profiles of `dc_clos`, `campus_lan`, `enterprise_branch`, and supported ISP variants deploy pre-rendered netlab configurations stored in the package ([Deploy stored configurations](#deploy-stored-configurations)).

## Pipeline stages and acceptance rules

Each stage addresses a distinct problem and preserves independent accountability:

| Stage | Responsibility | When used |
| --- | --- | --- |
| NetComplete | Solve unknown IGP costs and supported AS-local BGP import preferences under healthy and fault-state routing constraints | Routing sketches with supported unknowns; omitted for fully specified designs |
| netlab | Render device-specific syntax (FRR, IOS XR, SR Linux, RouterOS where supported) from the fixed design and solved values, or render FRR/IOS XR projections for static analysis | Translating designs into router configs; replaceable and adds no formal proof obligation |
| Batfish / NetKAT (KATch) | Compute modeled routing or packet-forwarding behavior from final candidates and compare against original predicates | Static acceptance within each analyzer's declared semantics |
| NIKA native checks | Observe real protocol sessions, installed routes, packets, fault effects, and verified recovery | Native acceptance; static analysis never substitutes for execution |

```mermaid
flowchart TD
    accTitle: Construction and independent verification of an environment
    accDescr: Original design and requirements feed NetComplete and netlab. Batfish checks generated configurations, then NIKA checks execution, faults, and recovery against the same original requirements.
    S["Original design and behavior requirements"]
    N["NetComplete<br/>solved costs and policy values"]
    L["netlab + retained NIKA bindings<br/>candidate device configurations"]
    B["Batfish / NetKAT<br/>modeled behavior vs. original requirements"]
    R["Native NIKA execution<br/>healthy behavior, counterexamples, faults, and recovery"]
    A["Accepted within declared scope"]
    S --> N
    N --> L
    L --> B
    B -- "static checks pass" --> R
    R -- "all required checks pass" --> A
    S -. "fixed design" .-> L
    S -. "original predicates" .-> B
    S -. "original predicates and fault expectations" .-> R
    L -. "same configurations" .-> R
```

Any failed or required unsupported check rejects the candidate. Deliberately broken negative controls must trigger their exact predeclared predicate violations in both static analysis and execution.

## Routing design and failure checks

The shared ISP and benchmark routing verification modules live under [`src/nika/workflows/validation/`](../src/nika/workflows/validation/):

- [`design.py`](../src/nika/net_env/isp/validation/design.py) constructs the ISP routing design model, healthy and outage contracts, and vendor-specific negative controls directly from topology and design inputs (never by parsing rendered configs).
- [`routing_checks.py`](../src/nika/net_env/routing_checks.py) defines declarative routing failure checks (`expected_failed_ids` and disjoint `unconstrained_ids` over original intent IDs). Every remaining healthy intent must pass, and unconstrained intents still require a concrete pass/fail observation (unsupported, skipped, missing, or erroneous results reject acceptance). For maximum-prefix incidents, if the affected peering is the last link between two ASes, required violations include their direct-exit preferences as well as the two directed adjacencies.
- [`experiments.py`](../src/nika/net_env/isp/validation/experiments.py) compiles benchmark-selected ISP profiles into the shared NetComplete/Batfish/native workflow. Max-prefix checks must distinguish targets by receiver, peer, and neighbor address, reject missing sessions, merge duplicates only when all three fields match, and preserve probe direction, fault state, and all equal-cost paths whenever reusing shortest paths. Verify with [`tests/nika/validation/test_benchmark_routing.py`](../tests/nika/validation/test_benchmark_routing.py).
- [`scenario.py`](../src/nika/workflows/validation/scenario.py) uses a supplied verifier or running NIKA Batfish service, otherwise launching a private loopback analyzer and removing it on exit or error so a stopped service stays stopped. NIKA renders a capability outside netlab only when the pinned netlab version cannot express it (recording each retained capability and reason under `configuration.retained` in `summary.json`).
- For [SR Linux OSPF](../src/nika/net_env/srl_validation.py), adjacencies must reach `full` on the original interface in the required area, leaving failed queries or incomplete protocol responses unresolved ([`tests/nika/validation/test_srl_isp_design.py`](../tests/nika/validation/test_srl_isp_design.py)). Registered SR Linux faults keep the [prepared failure](../src/nika/execution/fault_inject.py) instance to verify in-place recovery and re-check healthy requirements.

## Deploy stored configurations

Normal startup avoids running netlab on every launch by deploying pre-rendered configurations stored under each scenario's `rendered/` directory (`dc_clos`, `campus_lan`, and `enterprise_branch` for FRR and supported IOS XR sizes; ISP variants used by the working pool and current release). Regenerate after design edits with `--extra netlab`:

```bash
uv run nika env render --scenario enterprise_branch
uv run nika env render --scenario enterprise_branch --check
```

### Atomic publication and rollback contract

- `nika env render` writes each variant with a digest of the design and netlab version. At startup, NIKA recomputes the digest and stops with the regeneration command if the design drifted.
- `--check` reports all stale variants in one pass (including unreadable/invalid manifests and missing router files or scripts), exits nonzero with the regeneration command, and never modifies files. Verify against fresh netlab output with [`tests/nika/net_env/test_rendered_configs.py`](../tests/nika/net_env/test_rendered_configs.py).
- Publish one complete variant at a time by staging all files before replacing any installed file so readers always see one coherent generation (including on read-only installations).
- Restore the previous generation on any write error or interruption during replacement. If rollback itself fails, retain unrecovered files outside staging and attach the backup path to the original exception.
- Refuse to overwrite special files or a new output name occupied by an untracked file outside the previous valid manifest. When repairing a missing or invalid manifest, replace only the new design's exact output paths.
- Only an absent optional variant may fall back to NIKA's native renderer. Any existing variant with a missing/malformed manifest, compiler version mismatch, duplicate/unsafe names, incomplete inventory, or unreadable/empty files must be rejected.
- RouterOS in `dc_clos`, `campus_lan`, `enterprise_branch`, and IS-IS ISP deployments, plus unrendered ad-hoc ISP topologies, keep NIKA's native rendering. In `enterprise_branch` (FRR and IOS XR profiles), netlab's `tunnel.wireguard` plugin generates per-edge WireGuard scripts deployed from `/etc/netlab/`.

### Replay a verified construction

[`workflows/validation/scenario_build.py`](../src/nika/workflows/validation/scenario_build.py) replays a saved build only from a passing `summary.json` whose `configuration.sha256` entries match the original specification, solved parameters, and candidate files (including WireGuard scripts for `enterprise_branch`). Checksums detect drift relative to `summary.json`, so replay only builds from trusted sources. NetKAT builds verify `candidate.json` while the scenario's forwarding generator supplies runtime rules. SONiC builds cover static analysis only and are rejected for deployment because their saved FRR files omit full `config_db.json`. Replaying a static build supplies no native execution evidence.

## Shared Clos design

[`clos/design.py`](../src/nika/net_env/clos/design.py) and [`clos/requirements.py`](../src/nika/net_env/clos/requirements.py) fix data-plane nodes, attachments, addresses, bidirectional client-service ICMP reachability, and unowned-address isolation (`198.18.0.1`) across three Clos implementations before configuration generation:

| Implementation | Configuration construction | Acceptance |
| --- | --- | --- |
| `dc_clos` | Bind ASNs and link addresses, complete export decisions, render router configs | Batfish and native packet checks; eBGP adjacencies and installed next hops |
| `sdn_l3_clos` | Render OpenFlow rules and SELECT groups | NetKAT/KATch and native packet checks; controller and OVS state |
| `p4_dc_fabric` | Compile P4 program and render P4Runtime entries | NetKAT/KATch and native packet checks; compiled forwarding slice and P4Runtime state |

[`dc_clos/experiment.py`](../src/nika/net_env/dc_clos/experiment.py) adds routing requirements onto the shared communication contract. Endpoint outages require restoring declared endpoint routes and neighbors alongside interface state.

## SDN, P4, and cross-method verification

For SDN and P4, domain generators emit OpenFlow rules or P4Runtime entries directly (no NetComplete or netlab). NIKA builds a restricted forwarding model decided by [NetKAT](https://doi.org/10.1145/2535838.2535862) and [KATch](https://github.com/cornell-netlab/KATch), checking client-service reachability, unowned-address isolation, missing endpoint routes, and endpoint-interface outages with verified recovery. For P4, compilation also verifies projected LPM keys and forwarding actions. Static claims cover well-formed IPv4 ICMP with sufficient TTL and resolved neighbors, excluding full parser/extern correctness, ARP, queueing, stateful services, hash-specific ECMP delivery, and native waypoint mapping.

With `--runtime --compare-methods` on Kathara Linux-router deployments, [`method_comparison.py`](../src/nika/workflows/validation/method_comparison.py) compares Batfish static predictions, NetKAT checks on each router's installed main IPv4 FIB, and live native probes for every reachability and isolation intent, recording disagreements in `summary.json` (`method_comparison`) and per-intent tables under `method-comparison/` (marking `fib` as `unsupported` on non-Kathara or native vendor deployments, and `error` on FIB-modeling failures without aborting the run). VRFs, policy routing, packet filters, NAT, and tunnels remain outside the main-FIB model.

## Vendor profile scope and Batfish limits

Batfish static modeling rules, accepted parse warnings, FRR normalization, and SONiC snapshot limits live in [Scenario validation](scenario-validation.md#batfish-static-validation) and [SONiC snapshots](scenario-validation.md#sonic-snapshots). Because Batfish cannot parse SR Linux, RouterOS, or FRR IS-IS natively, static analysis renders those designs as FRR (or IOS XR for IS-IS) and records the projection under `static_analysis` in `summary.json`; only native execution verifies device-specific syntax.

| Environment family | Verification scope and boundary |
| --- | --- |
| ISP FRR and SR Linux | OSPF or IPv4 Level-2 IS-IS (shortest-path reduction with symmetric metrics 1 to 65,535), iBGP RR, and eBGP |
| ISP IOS XR | OSPF or IPv4 Level-2 IS-IS with no BGP; IS-IS adjacencies verified natively on XR |
| ISP RouterOS | OSPF with no BGP; static analysis reads FRR projection (netlab has no RouterOS IS-IS module) |
| ISP and `min3clos` on SONiC | Static acceptance only (`routing_model=sonic`); native verification uses `nika env run` |
| Clos, campus, enterprise, `min3clos`, direct BGP | Declared routing, communication, policy, and isolation; installed ECMP and overlay behavior verified natively |
| Ethernet environments with `device_profile: iosxr` | Size `s` mixed-vendor deployments (XRd spines in `dc_clos`, core in `campus_lan`, providers in `enterprise_branch`; remaining roles on FRR/Linux). Batfish analyzes XR and FRR together; XR faults restore saved running config ([native IOS XR routers](../docs/operations/scenarios/isp-wan-vendor.md#native-ios-xr-routers)) |
| Ethernet environments with `device_profile: routeros` | Size `s` RouterOS roles (all Clos routers; core/distribution/server-gateway in `campus_lan`; Site Edges in `enterprise_branch`). Static analysis reads FRR projections; Clos omits FRR ECMP predicates (RouterOS installs one best BGP path); RouterOS fault recovery restores changed `/export terse` menu groups and restarts OSPF after area renumbering |
| SDN and P4 | Restricted NetKAT forwarding checks plus native counterexamples, outages, and recovery (sizes `s`, `m`, `l`) |
| Kubernetes and `llmd_lab` | Readiness and runtime verification in [Scenario validation](scenario-validation.md); outside formal routing synthesis |

Before adopting netlab for a new design, compare its candidate against NIKA's native renderer via [`consistency.py`](../src/nika/workflows/validation/consistency.py) (where Batfish can model both). Equal projections confirm generator agreement only; static and native acceptance still govern correctness.

## Worked illustration: Abilene routing verification (non-normative)

This concise example illustrates how one OSPF/eBGP Abilene specimen (`isp_abilene`, 12 routers across AS 65001, AS 65002, and AS 65003, 15 links, uniform cost 10 reference policy, `dnvrng:eth1` link-down incident) moves through the pipeline:

1. **Fixed design and original requirements**: NIKA fixes AS membership, one iBGP route reflector per AS (`atlam5`, `dnvrng`, `chinng`), `/32` loopbacks, `/31` links, business prefixes (`198.51.100.0/24`, `198.51.101.0/24`, `198.51.102.0/24`), and six inter-AS exit preferences (for example, AS 65001 prefers AS 65003 over AS 65002 for `198.51.102.0/24`), compiling them into 133 concrete healthy predicates and 133 link-down predicates before synthesis.
2. **NetComplete completion**: Given unknown intra-AS OSPF costs and BGP import local preferences, NetComplete solves 20 symmetric cost bindings (all cost 1) and 10 neighbor import policies (setting `local-preference 2` on AS 65003 imports and `1` on AS 65002 imports in AS 65001) satisfying both healthy and link-down graphs simultaneously.
3. **netlab rendering**: netlab renders the solved design into target router configs (FRR prefix lists and route maps, or IOS XR prefix sets and route policies).
4. **Independent Batfish and native FRR execution**: Batfish and live FRR checks independently evaluate all 133 healthy predicates, all 133 link-down predicates, the 12 predeclared violations from withdrawing `washng`'s business prefix, the 2 directed BGP adjacency violations from a max-prefix incident on `hstnng` to `losang`, and full restoration of all 133 predicates after recovery.

Reproduce this illustration from a checkout of the `experiment` branch (see the [experiment guide](https://github.com/sands-lab/nika/blob/experiment/experiment/scenario_validation/README.md)):

```bash
uv run python experiment/scenario_validation/benchmark_isp.py benchmark/working/cases.yaml --scenario isp_abilene --output /tmp/abilene-input
uv run python experiment/scenario_validation/experiment.py /tmp/abilene-input/isp_abilene--ospf--ebgp--kathara/specification.json --config-generator netlab --runtime --output /tmp/abilene-verified
```
