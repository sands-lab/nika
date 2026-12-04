"""Replay evaluation runs through one experiment arm.

Arms:
  ours  guideline + growing knowledge base (records, signatures, lessons), all auto-accepted
  b1    guideline, empty memory for every run
  b2    guideline, empty knowledge base, raw findings of earlier runs appended to the prompt
  b3    open-ended agent audit with the ABC checklist, no class questions, tools, or memory

Each step audits one evaluation run in <ROOT>/runs/<bench>/<arm>/s<seed>/<NN>_<run>/.
Ours and b2 depend on the previous step; b1 and b3 steps are independent.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import trial_table  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent / "protocols" / "followup-v1"))
import fact_pass  # noqa: E402
import fact_table  # noqa: E402

HERE = Path(__file__).resolve().parent
SEQUENTIAL = {"ours", "ours2", "ours2c", "b2"}
# Arms that carry the accepted knowledge base and lessons from step to step.
MEMORY = C.MEMORY_ARMS
CHECKS = C.CHECK_ARMS
RAW_HISTORY_CHARS = 120_000  # about 30k tokens of raw findings for b2


def step_dir(bench: str, arm: str, seed: int, i: int, run: str) -> Path:
    return C.RUNS / bench / arm / f"s{seed}" / f"{i:02d}_{run}"


def history_dir(bench: str, work: Path, earlier: list[str]) -> Path | None:
    """Leaderboard-style scores of the runs audited before this one.

    Built from the audited dataset's own trial files, so planted grading or label
    defects appear in the history as they do in the trials.
    """
    if not earlier:
        return None
    hist = work / "history"
    for run in earlier:
        out = hist / run / "results" / "trials"
        if out.exists():
            continue
        for t in sorted((C.benchmark_dir(bench) / run / "trials").iterdir()):
            try:
                rj = json.loads((t / "run.json").read_text())
                gt = json.loads((t / "ground_truth.json").read_text())
                sub = json.loads((t / "submission.json").read_text())
                metrics = json.loads((t / "eval_metrics.json").read_text())
            except (OSError, json.JSONDecodeError):
                continue
            pred = [
                r.get("fault_type")
                for r in sub.get("root_causes") or []
                if isinstance(r, dict)
            ]
            C.write_json(
                out / t.name / "result.json",
                {
                    "trial_id": t.name,
                    "case_key": rj.get("case_key"),
                    "scenario": rj.get("scenario_name"),
                    "gt_fault_types": [
                        r.get("fault_type") for r in gt.get("root_causes") or []
                    ],
                    "predicted_fault_types": pred or None,
                    "metrics": metrics,
                },
            )
    return hist


def raw_findings(review: Path) -> str:
    """Groups the adjudicator judged real, as unprocessed text (b2 memory)."""
    try:
        groups = json.loads((review / "groups.json").read_text())
    except (OSError, json.JSONDecodeError):
        return ""
    lines = []
    for g in groups:
        if g.get("verdict") == "real":
            excerpt = (g.get("excerpts") or [""])[0]
            lines.append(
                f"- [{g.get('class')}] {g.get('claim')} | excerpt: {str(excerpt)[:300]} | {', '.join((g.get('refs') or [])[:3])}"
            )
    return "\n".join(lines)


def kb_index(kb: Path) -> str:
    import yaml

    rows = []
    for f in sorted((kb / "issues").glob("*.yaml")):
        d = yaml.safe_load(f.read_text())
        scope = d.get("scope") or {}
        rows.append(
            f"- {d['id']} [{d.get('class')}] {d.get('title')}: {d.get('summary', '')}"
            + (
                f" (scenarios: {', '.join(scope.get('scenarios', []))})"
                if scope.get("scenarios")
                else ""
            )
        )
    return "\n".join(rows)


CODEX_HOME = (
    C.ROOT / "codex-sub"
)  # copy of the user's ChatGPT login (authorized 2026-11-15)
NVM = Path.home() / ".nvm"
NODE_BIN = NVM / "versions" / "node" / "v24.21.0" / "bin"


def run_agent(
    work: Path,
    prompt: str,
    alias: str,
    readonly: list[Path],
    budget: int | None,
    max_turns: int,
) -> dict:
    """The audit agent: Codex for ``openai/<model>`` aliases, Claude Code otherwise."""
    (work / "prompt.md").write_text(prompt)
    if alias.startswith("openai/"):
        return run_codex(work, prompt, alias.removeprefix("openai/"), readonly, budget)
    return run_claude(work, prompt, alias, readonly, budget, max_turns)


def run_codex(
    work: Path, prompt: str, model: str, readonly: list[Path], budget: int | None
) -> dict:
    """Codex inside bwrap with the ChatGPT login, as in the leaderboard CI; JSON events in agent.jsonl."""
    env = {
        "CODEX_HOME": str(CODEX_HOME),
        "PATH": f"{NODE_BIN}:{C.PYTHON.parent}:/usr/local/bin:/usr/bin:/bin",
    }
    cmd = C.bwrap([*readonly, NVM], [work, CODEX_HOME], env) + [
        "--chdir",
        str(work),
        "codex",
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "--model",
        model,
        "--json",
        "-C",
        str(work),
        "-",
    ]
    used = {"input": 0, "output": 0, "cache_read": 0}
    stopped, api_error = None, None
    t0 = time.time()
    with (
        open(work / "agent.jsonl", "w") as log,
        subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=open(work / "agent.err", "w"),
            text=True,
        ) as p,
    ):
        p.stdin.write(prompt)
        p.stdin.close()
        for line in p.stdout:
            log.write(line)
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "turn.completed":
                u = ev.get("usage") or {}
                used["input"] += u.get("input_tokens", 0)
                used["cache_read"] += u.get("cached_input_tokens", 0)
                used["output"] += u.get("output_tokens", 0)
            elif ev.get("type") in ("turn.failed", "error"):
                api_error = str(ev.get("error") or ev.get("message"))[:500]
            if budget and used["input"] + used["output"] > budget:
                stopped = "budget"
                p.terminate()
                break
        rc = p.wait()
    return {
        "returncode": rc,
        "seconds": round(time.time() - t0),
        "tokens": used,
        "stopped": stopped,
        "api_error": api_error,
    }


def run_claude(
    work: Path,
    prompt: str,
    alias: str,
    readonly: list[Path],
    budget: int | None,
    max_turns: int,
) -> dict:
    """Claude Code inside bwrap; stream-json log in agent.jsonl. Stops at the token budget."""
    cfg = work / ".claude-config"
    cfg.mkdir(exist_ok=True)
    (cfg / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {"defaultMode": "bypassPermissions"},
                "skipDangerousModePermissionPrompt": True,
            }
        )
    )
    env = C.llm_env(alias) | {
        "CLAUDE_CONFIG_DIR": str(cfg),
        # Replicas come and go (preemption, idle release); retry a failed model request
        # for about half an hour instead of ending the agent and redoing the step.
        "CLAUDE_CODE_MAX_RETRIES": "60",
        # Extra request headers for the endpoint (JSON object in AUDIT_EVO_HEADERS).
        "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
            f"{k}: {v}"
            for k, v in json.loads(
                C.llm_env(alias).get("AUDIT_EVO_HEADERS") or "{}"
            ).items()
        ),
    }
    cmd = C.bwrap(readonly, [work], env) + [
        "--chdir",
        str(work),
        "claude",
        # The prompt goes on stdin: with a grown knowledge base it exceeds the
        # kernel's per-argument limit.
        "-p",
        "--model",
        alias,
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        "--max-turns",
        str(max_turns),
        "--strict-mcp-config",
    ]
    if "Qwen" in alias:
        # Qwen's vLLM 0.26 replicas reject Claude Code's default "high"; xhigh is that
        # runtime's own default and vLLM 0.19 ignores the field, so every Qwen replica
        # runs the model's default. DeepSeek accepts "high" and keeps it.
        cmd += ["--effort", "xhigh"]
    per_msg: dict[
        str, dict
    ] = {}  # stream-json repeats a message's usage per content block
    used = {"input": 0, "output": 0, "cache_read": 0}
    stopped = None
    t0 = time.time()
    with (
        open(work / "agent.jsonl", "w") as log,
        subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=open(work / "agent.err", "w"),
            text=True,
        ) as p,
    ):
        p.stdin.write(prompt)
        p.stdin.close()
        for line in p.stdout:
            log.write(line)
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "assistant" and (msg.get("message") or {}).get(
                "usage"
            ):
                per_msg[msg["message"].get("id", len(per_msg))] = msg["message"][
                    "usage"
                ]
                used = {
                    "input": sum(u.get("input_tokens", 0) for u in per_msg.values()),
                    "output": sum(u.get("output_tokens", 0) for u in per_msg.values()),
                    "cache_read": sum(
                        u.get("cache_read_input_tokens", 0) for u in per_msg.values()
                    ),
                }
            if msg.get("type") == "result":
                for u in (
                    msg.get("model_usage_since_last_result")
                    or msg.get("modelUsage")
                    or {}
                ).values():
                    used = {
                        "input": u.get("inputTokens", 0),
                        "output": u.get("outputTokens", 0),
                        "cache_read": u.get("cacheReadInputTokens", 0),
                    }
            if budget and used["input"] + used["output"] + used["cache_read"] > budget:
                stopped = "budget"
                p.terminate()
                break
        rc = p.wait()
    return {
        "returncode": rc,
        "seconds": round(time.time() - t0),
        "tokens": used,
        "stopped": stopped,
    }


def collect_decisions(work: Path) -> None:
    """Put the Verify agent's decisions in ``work/verify.json`` as a list.

    The agent works inside review/ and sometimes writes the file there or in the KB
    directory, or wraps the list in an object; a stray copy in the KB is removed so it
    is not carried into the next step.
    """
    target = work / "verify.json"
    found = [
        target,
        work / "review" / "verify.json",
        work / "review" / "kb" / "verify.json",
    ]
    data = None
    for f in found:
        if not f.exists():
            continue
        try:
            d = json.loads(f.read_text())
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            d = d.get("decisions")
        # Skip the placeholder written when no decisions were found.
        if isinstance(d, list) and any(
            isinstance(x, dict) and x.get("action") != "undecided" for x in d
        ):
            data = d
            break
    if data is not None:
        C.write_json(target, data)
    (work / "review" / "kb" / "verify.json").unlink(missing_ok=True)


def check_agent(work: Path, record: dict, output: str) -> None:
    """Fail the step if the agent hit API errors or left no output file.

    An agent cut off by an unavailable endpoint would otherwise pass for one that
    found nothing; a stopped budget is a normal end for b3.
    """
    result = {}
    for line in (work / "agent.jsonl").read_text().splitlines():
        if '"type":"result"' in line or '"type": "result"' in line:
            result = json.loads(line)
    # Hitting the turn limit is a normal end; the decisions written so far count.
    turn_limit = result.get("subtype") == "error_max_turns"
    api_error = (
        (result.get("is_error") and not turn_limit)
        or result.get("api_error_status")
        or record["agent"].get("api_error")
    )
    if record["agent"].get("stopped") == "budget":
        api_error = False
    if not api_error and not (work / output).exists() and output == "findings.json":
        # The open-ended auditor reported nothing; that is its result for this run.
        C.write_json(work / output, [])
        record["agent"]["no_findings_written"] = True
    if output == "verify.json":
        collect_decisions(work)
    if not api_error and not (work / output).exists() and output == "verify.json":
        # Out of turns, or ended without writing its decisions: the proposals stay, as
        # auto-accept would keep them, and are marked undecided for scoring.
        reason = "turn limit" if turn_limit else "no decisions written"
        C.write_json(
            work / output,
            [
                {"id": Path(f).stem, "action": "undecided", "reason": reason}
                for f in record.get("proposals") or []
            ],
        )
        record["agent"]["undecided"] = True
    if api_error or not (work / output).exists():
        record["agent"]["failure"] = {
            "api_error": api_error,
            "missing": None if (work / output).exists() else output,
        }
        C.write_json(work / "failed.json", record)
        raise RuntimeError(f"agent failed: {work}")


def pipeline_tokens(review: Path) -> dict:
    """Tokens of the scanner and adjudicator calls made in this step (cache hits cost none)."""
    tot = {"input": 0, "output": 0}
    calls = review / "scan-calls.jsonl"
    if calls.exists():
        for line in calls.open():
            r = json.loads(line)
            if not r.get("cached"):
                tot["input"] += r.get("prompt_tokens") or 0
                tot["output"] += r.get("completion_tokens") or 0
    verdicts = review / "verdicts-calls.jsonl"
    if verdicts.exists():
        for line in verdicts.open():
            res = json.loads(line).get("result") or {}
            if res.get("cached"):
                continue
            t = res.get("tokens") or [0, 0]
            tot["input"] += t[0]
            tot["output"] += t[1]
    return tot


def pick_alias(requested: str) -> str:
    """A fixed alias, or with ``auto`` the model alias of the run's model."""
    return C.ALIAS[C.MODEL_TAG] if requested == "auto" else requested


def do_step(a, i: int, run: str, earlier: list[str]) -> Path:
    work = step_dir(a.bench, a.arm, a.seed, i, run)
    if (work / "done.json").exists():
        return work
    work.mkdir(parents=True, exist_ok=True)
    a = argparse.Namespace(**{**vars(a), "alias": pick_alias(a.alias)})
    traj = C.benchmark_dir(a.bench) / run
    prev = step_dir(a.bench, a.arm, a.seed, i - 1, earlier[-1]) if earlier else None
    record = {
        "bench": a.bench,
        "arm": a.arm,
        "seed": a.seed,
        "index": i,
        "run": run,
        "alias": a.alias,
    }

    if a.arm == "b3":
        prompt = (
            (HERE / "prompts" / "open_audit.md")
            .read_text()
            .format(
                trajectories=traj,
                repo=C.REPO,
                work=work,
                classes=", ".join(taxonomy_ids()),
            )
        )
        record["agent"] = run_agent(
            work, prompt, a.alias, [C.TREE, C.REPO, traj], a.budget, a.max_turns
        )
        check_agent(work, record, "findings.json")
        (work / "failed.json").unlink(missing_ok=True)
        C.write_json(work / "done.json", record)
        return work

    # Memory carried into this step.
    kb_in = (prev / "review" / "kb") if (a.arm in MEMORY and prev) else C.EMPTY_KB
    lessons = work / "lessons.md"
    if not lessons.exists():
        if a.arm in MEMORY and prev and (prev / "lessons.md").exists():
            shutil.copy(prev / "lessons.md", lessons)
        else:
            lessons.write_text("# Audit lessons\n")
    hist = history_dir(a.bench, work, earlier) if a.arm in SEQUENTIAL else None

    review = work / "review"
    if not (review / "summary.json").exists():
        cmd = [
            str(C.PYTHON),
            str(HERE / "stage_review.py"),
            str(traj),
            "--workdir",
            str(review),
            "--kb",
            str(kb_in),
            "--repo",
            str(C.REPO),
            "--samples",
            "3",
            "--workers",
            str(a.workers),
            "--judge-workers",
            str(a.judge_workers),
        ]
        if hist:
            cmd += ["--history", str(hist)]
        env = C.llm_env(a.alias) | {
            "PATH": "/usr/bin:/bin",
            # ours2: only built-in signatures absorb groups before adjudication.
            **({"AUDIT_EVO_ABSORB": "builtin"} if a.arm in ("ours2", "ours2c") else {}),
        }
        t0 = time.time()
        with open(work / "review.log", "w") as log:
            rc = subprocess.run(
                cmd, env=env, stdout=log, stderr=subprocess.STDOUT
            ).returncode
        record["review"] = {"returncode": rc, "seconds": round(time.time() - t0)}
        if rc:
            C.write_json(work / "failed.json", record)
            raise RuntimeError(f"review failed: {work}")
        shutil.copytree(review / "kb", work / "kb.pipeline", dirs_exist_ok=True)
    C.check_partb_shared(a.bench, run, review, kb_in)

    before = {f.name for f in (kb_in / "issues").glob("*.yaml")}
    proposals = sorted(
        f.name
        for f in (review / "kb" / "issues").glob("*.yaml")
        if f.name not in before
    )
    memory = ""
    if a.arm in MEMORY:
        memory = (
            (
                (HERE / "prompts" / "memory_use.md").read_text()
                if a.arm in ("ours2", "ours2c")
                else ""
            )
            + "\nKnowledge base before this run (accepted records):\n"
            + (kb_index(kb_in) or "(empty)")
            + "\n\nLessons from earlier audits:\n"
            + lessons.read_text()
        )
    elif a.arm == "b2":
        raw = []
        for j, r in enumerate(earlier):
            raw.append(raw_findings(step_dir(a.bench, a.arm, a.seed, j, r) / "review"))
        text = "\n".join(x for x in reversed(raw) if x)[:RAW_HISTORY_CHARS]
        memory = "\nRaw findings from earlier audits (unreviewed, newest first):\n" + (
            text or "(none)"
        )
    factpass = a.evidence == "factpass"
    prompt = (
        (HERE / "prompts" / ("verify_fast.md" if factpass else "verify.md"))
        .read_text()
        .format(
            skill=C.SKILL,
            trajectories=traj,
            review=review,
            repo=C.REPO,
            lessons=lessons,
            work=work,
            proposals=", ".join(proposals) or "(none)",
            memory=memory,
        )
    )
    partb_context = ""
    if a.bench.startswith("partb"):
        # Part B: public task information for every arm; the checks only for CHECKS.
        partb_context = (HERE / "prompts" / "partb_task_info.md").read_text()
        if a.arm in CHECKS:
            partb_context += (HERE / "prompts" / "partb_checks.md").read_text()
        if not factpass:
            prompt += partb_context
        if a.evidence == "facts":
            # The same compact evidence for every arm of a facts run.
            (work / "fact_table.tsv").write_text(fact_table.build(traj))
            prompt += (
                (HERE / "prompts" / "partb_fact_table.md").read_text().format(work=work)
            )
        record["evidence"] = a.evidence
        record["phase_a"] = str(C.PHASE_A) if C.PHASE_A else None
    (work / "trial_table.tsv").write_text(trial_table.build(traj))
    # A retried step starts the agent again from the pipeline's KB and the carried lessons.
    shutil.rmtree(review / "kb")
    shutil.copytree(work / "kb.pipeline", review / "kb")
    if (work / "lessons.in.md").exists():
        shutil.copy(work / "lessons.in.md", lessons)
    else:
        shutil.copy(lessons, work / "lessons.in.md")
    budget = a.verify_budget or None
    if factpass:
        # One program-checked structured judgment over the fact table comes first and
        # spends from the same budget; the agent then reviews the proposals only.
        env = C.llm_env(a.alias)
        if not fact_pass.reusable(work, traj, env, partb_context + memory):
            for f in (
                "fact_pass.json",
                "fact_pass.reply.txt",
                "fact_pass.response.json",
            ):
                if (work / f).exists():
                    (work / f).rename(work / f"{f}.stale-{int(time.time())}")
            fact_pass.run(
                work,
                traj,
                env,
                partb_context + memory,
                f"audit-evo-factpass-{C.MODEL_TAG}-{work.parent.name}-{work.name}"[
                    :200
                ],
            )
        fp = json.loads((work / "fact_pass.json").read_text())
        record["fact_pass"] = {k: v for k, v in fp.items() if k != "kept_items"}
        if fp["status"] != "valid":
            # An unusable fact pass is not an empty answer: the step fails and stays
            # out of scoring.
            C.write_json(work / "failed.json", record)
            raise RuntimeError(f"fact pass invalid: {fp['invalid']}: {work}")
        used = (fp["usage"].get("prompt_tokens") or 0) + (
            fp["usage"].get("completion_tokens") or 0
        )
        budget = budget - used if budget else None
        if a.review_budget is not None:
            # The proposal review has its own small threshold, accounted apart from the
            # fact pass, whose checked output is already on disk and scorable.
            budget = (
                min(budget, a.review_budget) if budget is not None else a.review_budget
            )
        record["review_budget"] = a.review_budget
    record["proposals"] = proposals
    if budget is not None and budget <= 0:
        # The fact pass spent the budget: no review agent runs; the proposals stay
        # undecided and the step ends on the budget, not naturally.
        record["agent"] = {
            "skipped": "no review budget"
            if a.review_budget == 0
            else "budget spent by the fact pass",
            "stopped": "budget",
        }
        C.write_json(
            work / "verify.json",
            [
                {"id": Path(f).stem, "action": "undecided", "reason": "budget"}
                for f in proposals
            ],
        )
    else:
        record["agent"] = run_agent(
            work,
            prompt,
            a.alias,
            [C.TREE, C.REPO, traj],
            budget,
            min(300, max(a.max_turns, 80 + 6 * len(proposals))),
        )
        check_agent(work, record, "verify.json")
    record["pipeline_tokens"] = pipeline_tokens(review)
    record["proposals"] = proposals

    # Auto-accept: the agent's edited KB is the next step's input. Fall back if it broke the KB.
    def kb_ok() -> bool:
        return (
            subprocess.run(
                [
                    str(C.PYTHON),
                    "-m",
                    "nika.audit.cli",
                    "kb-validate",
                    "--kb",
                    str(review / "kb"),
                ],
                capture_output=True,
            ).returncode
            == 0
        )

    def add_facts() -> None:
        if factpass:
            record["fact_pass"]["records"] = fact_pass.records(
                json.loads((work / "fact_pass.json").read_text())["kept_items"],
                review / "kb",
                run,
            )

    add_facts()
    if not kb_ok():
        # The agent broke the KB: restore the pipeline's, then add the fact records again.
        shutil.rmtree(review / "kb")
        shutil.copytree(work / "kb.pipeline", review / "kb")
        record["kb_restored"] = True
        add_facts()
        if not kb_ok():
            C.write_json(work / "failed.json", record)
            raise RuntimeError(f"KB invalid after adding the fact records: {work}")
    # Matches of the accepted KB on this run, the basis for scoring.
    cmd = [
        str(C.PYTHON),
        "-m",
        "nika.audit.cli",
        "run",
        str(traj),
        "--kb",
        str(review / "kb"),
        "--repo",
        str(C.REPO),
        "--out",
        str(work / "audit-final.json"),
    ]
    if hist:
        cmd += ["--history", str(hist)]
    subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=open(work / "audit-final.err", "w")
    )
    (work / "failed.json").unlink(missing_ok=True)
    C.write_json(work / "done.json", record)
    return work


def taxonomy_ids() -> list[str]:
    import yaml

    data = yaml.safe_load((C.EMPTY_KB / "taxonomy.yaml").read_text())
    items = data.get("classes", data) if isinstance(data, dict) else data
    return [c["id"] for c in items]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", default="nika-0.2.0")
    ap.add_argument(
        "--arm",
        choices=["ours", "ours2", "ours2c", "b1", "b1c", "b2", "b3"],
        required=True,
    )
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--alias", required=True, help="Model alias.")
    ap.add_argument(
        "--workers", type=int, default=16, help="Parallel LLM calls per review."
    )
    ap.add_argument("--judge-workers", type=int, default=32)
    ap.add_argument(
        "--verify-budget",
        type=int,
        default=8_000_000,
        help="Token cap per Verify agent.",
    )
    ap.add_argument("--jobs", type=int, default=1, help="Parallel steps for b1 and b3.")
    ap.add_argument("--limit", type=int, help="Audit only the first N runs.")
    ap.add_argument("--budget", type=int, help="Token budget per step (b3).")
    ap.add_argument("--max-turns", type=int, default=300)
    ap.add_argument(
        "--evidence",
        choices=["raw", "facts", "factpass"],
        default="raw",
        help="Part B: facts adds fact_table.tsv and its prompt section for every arm; "
        "factpass runs one program-checked judgment over the table, then a Verify "
        "agent that reviews the proposals only (check arms).",
    )
    ap.add_argument(
        "--review-budget",
        type=int,
        help="factpass: token threshold of the proposal-review agent (0 skips it).",
    )
    a = ap.parse_args()
    C.check_partb_bench(a.bench, a.arm)
    C.check_partb_model(a.bench, pick_alias(a.alias))
    if a.evidence != "raw" and not a.bench.startswith("partb-"):
        raise SystemExit(f"--evidence {a.evidence} is defined for Part B benches only")
    if a.evidence == "factpass" and a.arm not in CHECKS:
        raise SystemExit("--evidence factpass is defined for check arms only")
    names = C.order(a.bench, a.seed)[: a.limit]
    if a.arm in SEQUENTIAL:
        for i, run in enumerate(names):
            print(do_step(a, i, run, names[:i]), flush=True)
    else:
        with ThreadPoolExecutor(a.jobs) as ex:
            for w in ex.map(lambda x: do_step(a, x[0], x[1], []), enumerate(names)):
                print(w, flush=True)


if __name__ == "__main__":
    main()
