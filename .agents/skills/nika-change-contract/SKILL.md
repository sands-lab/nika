---
name: nika-change-contract
description: Change a NIKA contract safely. Use when a change alters a public interface, CLI or MCP behavior, evaluation or scoring, or ground truth. Also use it for a change to a registry, failure or scenario compatibility, benchmark tasks, or a boundary between packages. Also use it when a refactor must prove that a contract still holds. Covers design-first review, versioning classification, multi-PR proposals, regenerating derived artifacts, pull request evidence, and fresh-context review.
---

# Change a NIKA contract

A contract is a behavior that callers, agents or published results rely on. This skill gives the order of work for changing one. The [specification index](../../../specs/README.md) names the authoritative spec and the boundary tests for each area. Read that row before you start.

## 1. Identify the boundary

1. Find the row in [Find a contract](../../../specs/README.md#find-a-contract) that matches the change. Read the linked spec section and its boundary tests.
2. Name the caller and the guarantee at risk.
3. Write the expected result for one valid input and for one rejected or boundary input.
4. For a bug, reproduce the violation with a failing check before you fix it.
5. For a refactor, name the unchanged guarantee and the check that will show equivalence.

Check current catalogs and counts with commands, not with memory:

```shell
uv run nika env list
uv run nika failure list
uv run nika agent list
```

## 2. Classify the change

Apply the [versioning policy](../../../VERSIONING.md) by effect, not by the file you edit:

| Class | The change | Example |
| --- | --- | --- |
| Edition | Substantially expands the task set or redesigns the benchmark or its evaluation protocol. | A redesigned evaluation protocol, or a large set of new tasks. |
| Revision | Corrects tasks, ground truth, scoring or execution behavior that affects evaluation. | A failure injection fix that changes what the agent observes, or a scoring fix. |
| Patch | Changes software without a material effect on tasks, evaluation conditions or scoring. | A faster task loader that produces identical resolved tasks and scores. |

* A change can be only in the orchestrator or frontend. It still needs a revision when it changes what an agent encounters or how its answer is scored.
* Published releases under `benchmark/releases/` never change. A correction ships as a new version.
* Record the class and the reason in the pull request description.

## 3. Agree on the design before the code

Choose the path by the size of the decision:

* **Small fix with an obvious design.** Update the contract and its tests in the same pull request as the code.
* **Change that needs design decisions** (it spans components, changes a guarantee that callers rely on, or restructures packages). Agree on the design before you write code. Open a draft pull request whose description holds the design, and wait for maintainer approval before you write code. The design states:
  * the problem, goals and non-goals
  * the [preserved behavior](../../../specs/architecture.md#boundaries) it must keep
  * the alternatives you considered
  * the files it changes
  * a verification plan that names a test or a live session check for each guarantee.
* **Change that spans several pull requests.** Write a [design proposal](../../../specs/README.md#change-a-contract). Get approval for it before the first implementation pull request. A proposal does not change a current contract until its guarantees ship. Each pull request that ships part of it updates the affected spec and tests.

Keep proposed interfaces out of `docs/` until they ship.

## 4. Implement in one home per rule

1. Express the interface as a Python type or protocol. Validate external input with the shared schema at the boundary.
2. Update the spec section and its tests in the same pull request as the behavior. Link to schemas, registries and generated files instead of copying them into prose.
3. Update user guides under `docs/` only when a reader's actions change. Use the [nika-docs skill](../nika-docs/SKILL.md) for that.
4. Do not weaken, skip or delete tests, fixtures, release digests or allowlists to make the change pass. If a test or contract looks wrong, stop and report the conflict to the user.

## 5. Regenerate derived artifacts

Run the commands that match what you changed, then review every diff:

| You changed | Run |
| --- | --- |
| Failure or scenario compatibility, targets, taxonomy, root-cause identity or ground truth | `uv run nika benchmark generate` |
| The failure registry or failure evidence | `uv run python scripts/failure_sources.py --require-complete --write-docs` |
| Failure or scenario coverage | `uv run python scripts/render_coverage_matrix.py --write-docs` |
| Device-profile compatibility | `uv run nika benchmark validate-profiles --environment <scenario> --device-profile <profile>` |

Never edit generated files under `benchmark/working/` or `specs/generated/` by hand.

## 6. Verify both directions

1. Map each changed rule to its implementation and to a test that can fail.
2. Map each changed observable behavior to the rule it affects.
3. Run the boundary tests from the spec row, the architecture gate, Ruff and Pyright:

   ```shell
   uv run pytest -q -m contract tests/ci/test_authoring_boundaries.py
   uv run ruff format && uv run ruff check
   uv run --group p4 --group typecheck python scripts/generate_p4_stubs.py && uv run --group typecheck pyright
   ```

4. For executable network behavior, verify the change in a real NIKA session (see the [nika-author-task skill](../nika-author-task/SKILL.md#5-verify-in-a-live-session)).
5. Before you mark the pull request ready, check each changed statement in the specs and guides against the code.

## 7. Write the pull request evidence

Put this checklist in the pull request description:

```markdown
## Contract
- Spec section: <link to the affected section>
- Versioning class: <edition | revision | patch>, because <effect on tasks or scoring>
- Changed guarantees: <list>, or "none (refactor)"
- Preserved guarantees: <list>

## Verification
| Guarantee | Check | Result |
| --- | --- | --- |
| <guarantee> | <test node ID or live session command> | <pass, with run or log reference> |

## Unverified paths
- <path and reason>, or "none"

## Fresh-context review
- <finding> -> <resolution>
```

A passing end-to-end score alone does not prove a contract. For example, a refactor of report freezing must show two guarantees. The frozen report passed to submission is unchanged, and diagnosis tools stay blocked during submission. Check a valid report, a blank report and the phase boundary separately.

## 8. Run a fresh-context review

Give the design, and later the finished diff, to a reviewer that has not seen your conversation or conclusions. Start a new agent session or subagent and pass it only:

* the design or the diff
* the affected spec sections
* the paths of the changed code and tests.

Use this prompt:

```text
Review this change against the NIKA contracts it touches. Read the listed spec sections and the code. List every flaw you find: a rule without a failing test, a behavior change without a spec update, a versioning class that does not match the effect on tasks or scoring, a weakened or skipped test, or a stale statement in specs or docs. Give the file and line for each finding.
```

Record each finding and its resolution in the pull request. A review does not replace tests.
