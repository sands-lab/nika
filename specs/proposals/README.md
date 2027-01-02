# Design proposals

A proposal records the design of a change that spans several pull requests before its guarantees ship. A change that fits in one pull request keeps its design in the draft pull request description, as [Change a contract](../README.md#change-a-contract) describes. A proposal never defines current behavior: the authored specs in [`specs/`](../README.md) do, and they change only in the pull request that ships the behavior.

## When to write one

Write a proposal when a design decision must hold across pull requests, for example a contract change rolled out in stages, a package restructuring, or a new subsystem whose first pull request does not yet exercise every guarantee. The maintainer approves the proposal before the first implementation pull request is merged.

## File and frontmatter

Name the file `NNNN-short-title.md`, where `NNNN` is the next unused four-digit number in this directory. Numbers are never reused. Start the file with YAML frontmatter:

```yaml
---
status: draft
prs: []
supersedes: []
---
```

| Field | Meaning |
| --- | --- |
| `status` | `draft` while under discussion, `accepted` once the maintainer approves the design, `shipped` once every guarantee lives in an authored spec, or `withdrawn` when abandoned. |
| `prs` | Pull request numbers that implement the proposal, in merge order. |
| `supersedes` | Spec files or anchors, such as `contracts/lifecycle-protocol.md#fault-presence`, whose rules the proposal changes once shipped. |

A `shipped` proposal lists in `prs` the pull request that moved its last guarantee into a spec. A `withdrawn` proposal states the reason in one sentence under its title.

## Sections

Use these headings in order. Leave out a section only when it does not apply, and say why in one sentence.

1. **Problem.** The caller, the guarantee at risk, and one valid input and one failing or boundary input with their expected results.
2. **Goals and non-goals.**
3. **Preserved behavior.** The items from the architecture [boundaries](../architecture.md#boundaries) the change must keep, and how each is verified.
4. **Design.** The contracts, types and files that change, by spec and package layer.
5. **Alternatives considered.** Each alternative with the reason it was rejected.
6. **Rollout.** The pull requests in order and what each one ships.
7. **Verification plan.** For each guarantee, the test or lab run that shows it, and any path left unverified.
8. **Versioning.** The effect under the [versioning policy](../../VERSIONING.md): edition, revision, patch, or none.

## Links

Shipped specs under `specs/`, the guides under `docs/`, `README.md` and `AGENTS.md` never link a proposal as the description of current behavior. Only this file and pull request descriptions link individual proposals. When a proposal ships, its guarantees move into the authored specs, each with its own rule ID and check, and the proposal stays here as the design record.
