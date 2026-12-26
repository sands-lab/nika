# Failures

This directory holds the injectable failures. The [fault lifecycle contract](../../../specs/fault-lifecycle.md) defines registration, compatibility, targets, evidence and recovery. `specs/failure-sources.json` holds the authored facts and public evidence for every registered failure. Edit it, then run `uv run python scripts/failure_sources.py --write-docs` to regenerate the catalog pages in `specs/generated/failures/`. Load the [nika-author-task skill](../../../.agents/skills/nika-author-task/SKILL.md) for the full procedure.

## Rules

* Model a failure as the root cause and the resource it changes, never as the symptom an operator sees.
* Base each failure on a real incident, a standard, vendor practice or an established failure mode. Record that evidence in `specs/failure-sources.json`.
* Place one registered `Failure` subclass per root cause in the matching domain directory. Declare `failure_domain`, `root_cause_name` and a Pydantic `Params` model.
* Put logic that several failures or domains share in `support/`. Several failures in one module can share a resource mapping. Put that mapping on an unregistered base class, never on another registered failure.
* Do not add new imports from one concrete failure domain into another. Move the shared part into `support/` instead.
* Do not read private `failure._*` attributes outside the domain that defines them, including from `support/`. Expose a public attribute or pass a parameter. Gate: `test_no_private_failure_attribute_access_outside_failures`.
* Declare compatibility with `TAGS`, `required_scenario_capabilities`, `supported_backends` and `native_router_operations`. Never list scenario names.
* Write `description` for the agent's answer ontology. It must not reveal the injection method, artifact names or verification evidence.
* Save the original state in `inject_fault()`. Restore it and read it back in `recover_fault()`, and report failure when the readback differs.
* Use `ctx.rng` for every random choice in benchmark target generation, so generated tasks stay reproducible.
* Implement `oracle_playbook()` with MCP tool calls the agent can make on the target node.

## Keep generated views in sync

After you add, rename or change a failure, run these commands and review the diffs:

```shell
uv run python scripts/failure_sources.py --require-complete --write-docs
uv run python scripts/render_coverage_matrix.py --write-docs
uv run nika benchmark generate
```

Edit `specs/failure-sources.json`, never the generated pages in `specs/generated/failures/`. `tests/documentation/test_failure_sources.py` fails when the registry, `specs/failure-sources.json` and the generated pages disagree.

## Check the failure

* Offline: `tests/nika/failures/test_resource_mapping.py`, `test_recovery_lifecycle.py` and `test_oracle_playbooks.py`.
* Live: inject the failure in a running session, observe the symptom with `nika exec`, recover it, and close the session.
