# Network environments

This directory holds the network environments (scenarios). Each scenario has its own package with a `scenario.py` that declares one or more `NetEnvSpec` entries. The registry discovers the scenario from that file. The [scenario validation contract](../../../specs/scenario-validation.md) defines the authoring checklist, readiness checks and runtime validation. Load the [nika-author-task skill](../../../.agents/skills/nika-author-task/SKILL.md) for the full procedure.

## Rules

* Declare scenario metadata (tags, sizes, backends, device profiles, capabilities, coverage variants) on the `NetEnvSpec` only. Do not repeat it on the class or in a shared list.
* Express what failures and verifiers need as capabilities from `capabilities.py`. Gate: `test_scenario_capabilities_use_closed_vocabulary`.
* Never edit a shared verifier, registry, probe or target helper for one scenario. Override the matching `NetEnvSpec` or `NetworkEnvBase` hook inside the scenario package.
* Scenario packages never import each other, and `net_env` never imports `failures`. Gates: `test_shared_code_does_not_depend_on_concrete_scenarios`, `test_one_way_package_layering`.
* Keep imports in `scenario.py` light, so that `nika env list` works without an emulator installed.
* Keep the environment minimal, but keep the devices and protocols that the incident and its diagnosis need.
* Pin images: `nika_image("<name>")` for local builds and `repo:tag@sha256:<digest>` for upstream images.
* Implement `startup_verify_lab()` as a bounded readiness check and `verify_lab()` as the full healthy check. Both return `build_lab_verify_result(...)` with stable boolean `checks`.
* Put business traffic in `business_workload()` and probe endpoints in `default_probe_path()` and `host_probe_path()`.
* Cover every applicable backend and device profile in the selected benchmark inventory, and report an unsupported capability explicitly.
* Keep authored requirements independent of generated outputs, so that a verifier never checks a configuration against itself.
* Keep synthesis and formal-validation experiments opt-in, and leave the normal startup path unchanged unless asked.
* Use synthesis and verification tools such as Batfish or NetKAT only within their supported semantics. Record what NIKA still checks itself in [scenario verification](../../../specs/scenario-verification.md).

## Keep generated views in sync

After you add a scenario or change its compatibility, run:

```shell
uv run python scripts/render_coverage_matrix.py --write-docs
uv run nika benchmark generate
```

`tests/documentation/test_coverage_matrix.py` fails when the committed matrix drifts from the registry.

## Check the environment

* Offline: `tests/nika/net_env/test_scenario_discovery.py` and `tests/nika/net_env/test_validation_contract.py`.
* Live: start the scenario with `nika env run`, inspect routes, sessions and reachability with `nika exec`, and close the session.
