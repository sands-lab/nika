---
scope:
  - src/nika/audit/ci.py
  - .github/workflows/submission-audit.yml
  - config/systemd/nika-github-runner@.service
  - .github/workflows/letta-docs-review.yml
  - scripts/review_docs.py
tests:
  - tests/skills/test_submission_audit.py
status: implemented
---

# Review runners and audit jobs

This contract covers self-hosted GitHub Actions review runners, PR documentation review, submission-audit CI (`nika.audit.ci`), and reviewer response caching. For offline CI test partitioning and static gates, see [Test contracts](testing.md#offline-ci-partitioning).

## Maintain self-hosted review runners

Documentation review and submission audit use separate GitHub Actions runner registrations that may share a host with sufficient CPU, memory, and local disk. Each registration runs one job at a time in its own working directory.

| Instance | Repository | Routing label |
| --- | --- | --- |
| `docs-review` | `sands-lab/nika` | `nika-docs-fallback` |
| `nika-audit` | `sands-lab/nika` | `nika-audit` |
| `leaderboard-audit` | `sands-lab/nika-leaderboard` | `nika-audit` |

The documentation fallback requires Python 3.10+ and at least one logged-in reviewer CLI, trying Codex CLI, then Claude Code (`claude`), then Antigravity CLI (`agy`), advancing only when a CLI is absent or out of quota/credits and failing on any other error. On Linux, Codex requires `codex --no-daemon exec --help` support and its [sandbox prerequisites](https://developers.openai.com/codex/concepts/sandboxing#prerequisites) (including `bubblewrap`).

Place `<root>` (for example `/srv/nika`) on local disk owned by the runner user rather than a network-mounted home directory. Because the service sets `HOME=<root>/home`, log reviewer CLIs and `gh` in under that `HOME`. Register each instance under `<root>/github-runners/<instance>` (using `--no-default-labels --labels nika-audit` for audit runners so generic self-hosted jobs cannot claim them), keeping registration tokens outside the repository. Install Git, Python 3, `uv`, and `gh` for the runner user; audit runners also require logged-in Codex CLI (`codex login status`) and authenticated `gh` for proposal publication. If any CLI, `clab`, or `gnmic` lives outside `<root>/home/.local/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, and `/sbin`, set a complete `PATH` in `<root>/github-runner.env` (retaining `/usr/sbin` and `/sbin` so `heavy-lab` finds `ip` and `tc`) and restart after active jobs finish.

Install the shared [systemd template](../config/systemd/nika-github-runner@.service) so instances run at boot without a login session:

```shell
RUNNER_USER=nika-runner
RUNNER_ROOT=/srv/nika
sed -e "s|@RUNNER_USER@|$RUNNER_USER|g" -e "s|@RUNNER_ROOT@|$RUNNER_ROOT|g" \
  config/systemd/nika-github-runner@.service |
  sudo tee /etc/systemd/system/nika-github-runner@.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now nika-github-runner@docs-review.service \
  nika-github-runner@nika-audit.service nika-github-runner@leaderboard-audit.service
```

The shared template sets `UMask=0077` to protect reviewer CLI credentials on audit hosts. On a dedicated `heavy-lab` host (which holds no credentials), override `UMask` and `Nice` with a systemd drop-in so generated Kathara container files remain readable by non-root daemons such as FRR and nginx:

```shell
sudo install -d /etc/systemd/system/nika-github-runner@heavy-lab.service.d
printf '[Service]\nNice=0\nUMask=0022\n' | sudo tee /etc/systemd/system/nika-github-runner@heavy-lab.service.d/heavy-lab.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart nika-github-runner@heavy-lab.service
```

Inspect logs with `systemctl status nika-github-runner@<instance>` and `journalctl -u nika-github-runner@<instance>`. Before moving a registration, drain its running job, stop its service, and verify the replacement with a real workflow run. Repository-scoped runners accept jobs only from their registered repository (including reusable workflows called by it).

## Run leaderboard submission audits

Leaderboard CI invokes the reusable [submission audit workflow](../.github/workflows/submission-audit.yml) (`nika_ref: dev` by default), running [`python -m nika.audit.ci`](../src/nika/audit/ci.py) across two stages pinned to the same NIKA checkout commit:

1. **`validate` stage (`AUDIT_STAGE=validate`)**: Validates paired scores and trajectories against the [reviewed knowledge base](../src/nika/audit/kb_data/) ([`nika.audit.kb`](../src/nika/audit/kb.py)), checks secrets, uploads evidence artifacts, and sets `reviewable=true` only when trajectory audit completes with zero detected secrets. Validation errors still fail the entry even if review runs.
2. **`review` stage (`AUDIT_STAGE=review`)**: Runs on `pull_request_target` or `workflow_dispatch` when `reviewable=true`, reviewing the exact trajectory revision via `REVIEW_COMMAND` in [`nika.audit.ci`](../src/nika/audit/ci.py) with read-only sandboxing and shell tools disabled, evaluating source evidence at the recorded commit via [`nika.audit.source`](../src/nika/audit/source.py), replaying candidate rules in a copied knowledge base, and uploading review artifacts.

`publish_proposals` defaults to `false`. A trusted manual `workflow_dispatch` with `publish_proposals=true` opens deduplicated issues and a draft knowledge PR after a complete review; maintainers must verify cited steps and rule scope before merging candidate rules. Remaining scan errors or unsupported source checks block proposal publication.

Diagnose failed reviews via `review/scan-calls.jsonl` (all completed and failed attempts) and `review/scan.jsonl` (current per-sample results). Failed CLI samples get one failed-only retry when retries are enabled, and CI caps concurrent model calls at eight (bounded by runner CPU count).

Configure `HF_TOKEN` on the caller repository for restricted trajectories. The leaderboard caller uses `pull_request_target` so fork scores are read strictly as data while only the trusted NIKA checkout executes.

### Reviewer responses and caching

The [trial scanner](../src/nika/audit/scan.py) and [cohort reviewer](../src/nika/audit/cohort_audit.py) must distinguish an explicit empty findings list from a missing, malformed, or incomplete response:

- Require exactly one findings object and nonnegative integer token counts where supplied. Treat a null answer at the length limit as a truncated attempt, merge usage across stream events, and reject trailing output for a finished choice.
- Require trial citations to carry an integer step (or decimal string representing one), require cohort citations to match a row sent to that reviewer, and verify excerpts against cited evidence.
- Accept findings only from a successful final response per packet while preserving error, usage, and timing metadata for failed attempts (including interrupted streams); a valid retry replaces earlier claims.
- Reuse a cached response only when endpoint, model, command, generation settings, instructions, and input all match, keeping credentials out of cache keys.

[`nika.audit.responses`](../src/nika/audit/responses.py) must re-validate cached replies before reusing findings or verdicts, treating mismatched parsed content, missing or inconsistent verdict token totals, and unreadable JSON as cache misses. On journal replay, preserve a complete final record even without a trailing newline, discard only an unfinished trailing record, and stop replay on a malformed complete trial record. Verify malformed replies, retry accounting, source verification, and cache isolation with [`tests/skills/test_submission_audit.py`](../tests/skills/test_submission_audit.py).

## Read the documentation check on a PR

Branch protection requires `Check if docs passed` on `dev` and `main`. For a ready-for-review PR targeting either branch with surviving changes to `README.md` or `docs/`, the check requires a passing report on the selected test-merge revision. Hosted Letta reviews first; if it hands off without a valid report, the self-hosted fallback reviews the same revision and names itself in the PR comment. PRs with no surviving doc changes pass once `Select docs` inspects the changed-file list, without waiting for the test merge.

When a PR already has a review comment, the fallback reviewer receives that comment and the diff since it. For either reviewer, the workflow downgrades blocking findings on unchanged text in previously reviewed files to optional unless the prior review blocked the same location, while findings on changed text retain their severity and resolved findings can be dropped (skipped if the prior commit is unavailable).

Inspect the `Check if docs passed` job summary (or the fallback job summary if commit verification failed) and the `docs-review-<PR>` artifact (`reviewed_commit`, `reviewer`) for auditability.

Fork PRs with doc changes stay skipped and fail the check until a maintainer reviews the diff and applies `run-docs-review` (renewing after any new push or reopen by removing and re-adding the label; requires repository `pull_request_target` permission):

```shell
gh pr edit <number> --add-label run-docs-review
```

- **No run or target change**: Follow recovery steps in `Select docs` or resolve merge conflicts. Changing the base branch does not trigger a new run; push a commit (or re-apply `run-docs-review` on a fork with doc changes).
- **Failed check or queued fallback**: Read the failed job log (and runner transcript path if unclear) or verify that a `nika-docs-fallback` runner is online.
- **Outdated review**: Push a new commit (or renew fork approval) when PR head moved; **Re-run all jobs** refreshes only when only the test merge changed.
