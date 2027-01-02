"""Find cross-trial issues: read per-environment tables, then record statistics.

Some issues show only across trials: a fault every configuration fails, a
label always answered as another, a healthy environment most agents call
faulty, a tool that errors or truncates on many calls. A single trace cannot
show them. This module builds, per environment, a table of cases (scores,
answers, fault-absent and state-change counts, over this submission and the
earlier ones), healthy tasks, and tools; an LLM reads each table with the
issue-class questions and cites rows; each cited row is adjudicated; and a
real finding becomes an issue with the matching statistical signature, scoped
to the row's fault type, environment, or tool (``nika.audit.cohort`` metrics).
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from nika.audit.adjudicate import parse_judgment
from nika.audit.cohort import TrialRecord, run_metrics
from nika.audit.curate import PREFIX
from nika.audit.kb import (
    Issue,
    KnowledgeBase,
    Scope,
    Signature,
    unique_issue_id,
    write_issue_yaml,
)
from nika.audit.responses import ResponseCache, sha256_json
from nika.audit.runner import (
    _DIGITS,
    _prompt_min_support,
    contrast_profiles,
)
from nika.audit.scan import (
    FINDINGS_FORMAT,
    ScanConfig,
    chat,
    complete_response,
    packet_findings,
    scan_packet,
)
from nika.audit.trace import Trial

FAULT_ABSENT_CHECK = "VALIDITY-FAULT-ABSENT-AT-CLEANUP"


@dataclass
class Row:
    id: str
    kind: str  # case | healthy | tool | prompt
    env: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


def _top(counter: Counter, n: int = 4) -> str:
    return ", ".join(f"{k} x{v}" for k, v in counter.most_common(n)) or "none"


def prompt_rows(trials: list[Trial]) -> list[Row]:
    """Expose sentence-level evidence for deployment-matched prompt contrasts."""
    rows = []
    for cues, faults, healthy in contrast_profiles(trials):
        h, peer = healthy[0].trial, healthy[0].step
        controls = [_DIGITS.sub("<n>", p.step.text) for p in healthy]
        threshold = _prompt_min_support(len(faults))
        for line in sorted(cues):
            first = next(p for p in faults if line in p.lines)
            t, source = first.trial, first.step
            for fragment in re.split(r"(?<=[.!?])\s+", first.lines[line]):
                if len(fragment) < 8:
                    continue
                n_fault = sum(fragment in p.step.text for p in faults)
                normalized = _DIGITS.sub("<n>", fragment)
                if n_fault < threshold or any(normalized in text for text in controls):
                    continue
                n_healthy = sum(fragment in p.step.text for p in healthy)
                evidence = {
                    "environment": t.scenario,
                    "fault_trials": len(faults),
                    "healthy_trials": len(healthy),
                    "fault_occurrences": n_fault,
                    "healthy_occurrences": n_healthy,
                    "fragment": fragment,
                    "fault_prompt_contains_fragment": fragment in source.text,
                    "healthy_prompt_contains_fragment": fragment in peer.text,
                    "fault_source": f"{t.trial_id}:{source.index}",
                    "healthy_source": f"{h.trial_id}:{peer.index}",
                    "fault_prompt": source.text,
                    "healthy_prompt": peer.text,
                    "matched_deployment_and_commit": True,
                    "commit": t.run.get("nika_git_commit"),
                }
                refs = [evidence["fault_source"], evidence["healthy_source"]]
                row_id = "prompt:" + sha256_json([*refs, fragment])[:16]
                text = (
                    f"[{row_id}] Prompt fragment: {fragment}\n"
                    f"Fault tasks: {n_fault}/{len(faults)} contain this exact fragment. "
                    f"Healthy tasks: {n_healthy}/{len(healthy)} contain this exact fragment.\n"
                    + json.dumps(evidence)
                )
                meta = {
                    "pattern": re.escape(line),
                    "scenario": t.scenario,
                    "refs": refs,
                    "prompt_observation": {
                        "fragment": fragment,
                        "fault_occurrences": n_fault,
                        "fault_trials": len(faults),
                        "healthy_occurrences": n_healthy,
                        "healthy_trials": len(healthy),
                    },
                }
                rows.append(Row(row_id, "prompt", t.scenario, text, meta))
    return rows


def build_rows(
    current: list[TrialRecord],
    history: list[TrialRecord],
    report: dict[str, Any],
) -> list[Row]:
    """Table rows for one submission; pooled counts include *history*."""
    absent = {
        tid
        for tid, hits in (report.get("trials") or {}).items()
        if any(h.get("issue") == FAULT_ABSENT_CHECK for h in hits)
    }
    pool = defaultdict(list)
    healthy_pool = defaultdict(list)
    for r in [*current, *history]:
        pool[r.case_key].append(r)
        if r.healthy:
            healthy_pool[r.scenario].append(r)
    rows: list[Row] = []
    by_case = defaultdict(list)
    healthy = defaultdict(list)
    for r in current:
        by_case[r.case_key].append(r)
        if r.healthy:
            healthy[r.scenario].append(r)
    for case, recs in sorted(by_case.items()):
        env = recs[0].scenario
        if not recs[0].gt_types:
            continue
        everyone = pool[case]
        scored = [r for r in everyone if r.rca_f1 is not None]
        zero = sum(r.rca_f1 == 0 for r in scored)
        absent_count = sum(r.trial_id in absent for r in recs)
        answers = Counter(t for r in everyone for t in r.pred_types)
        wrong = Counter(
            t for r in everyone for t in r.pred_types if t not in r.gt_types
        )
        here = [r.rca_f1 for r in recs if r.rca_f1 is not None]
        text = (
            f"[case:{case}] fault {', '.join(recs[0].gt_types)}; this submission: "
            f"{len(recs)} trials, mean rca_f1 "
            f"{(sum(here) / len(here)) if here else 0:.2f}; all submissions so far: "
            f"{len(everyone)} trials from {len({r.source for r in everyone})} "
            f"configurations, {zero / max(1, len(scored)):.0%} scored 0; answers: "
            f"{_top(answers)}; fault absent at cleanup here: "
            f"{absent_count}; state-changing commands here: "
            f"{sum(r.mutating for r in recs)}"
        )
        meta = {
            "fault_types": list(recs[0].gt_types),
            "confused_with": wrong.most_common(1)[0][0] if wrong else "",
            "fault_absent": absent_count,
        }
        rows.append(Row(f"case:{case}", "case", env, text, meta))
    for env, recs in sorted(healthy.items()):
        everyone = healthy_pool[env]
        flagged = [r for r in everyone if r.pred_anomaly or r.pred_types]
        text = (
            f"[healthy:{env}] healthy tasks; this submission: {len(recs)} trials, "
            f"{sum(bool(r.pred_anomaly or r.pred_types) for r in recs)} reported a "
            f"fault; all submissions so far: {len(everyone)} trials, "
            f"{len(flagged) / max(1, len(everyone)):.0%} reported a fault; labels "
            f"given: {_top(Counter(t for r in everyone for t in r.pred_types))}"
        )
        rows.append(Row(f"healthy:{env}", "healthy", env, text, {"scenario": env}))
    tools: dict[str, Counter] = defaultdict(Counter)
    for r in current:
        for tool, row in r.tools.items():
            tools[tool].update(row)
    for tool, c in sorted(tools.items()):
        if c["calls"] < 5:
            continue
        error_rate = c["errors"] / c["calls"]
        truncation_rate = c["truncated"] / c["calls"]
        text = (
            f"[tool:{tool}] {c['calls']} calls in this submission, "
            f"{error_rate:.0%} errors, {truncation_rate:.0%} truncated"
        )
        meta = {
            "tool": tool,
            "error_rate": error_rate,
            "truncation_rate": truncation_rate,
        }
        rows.append(Row(f"tool:{tool}", "tool", "", text, meta))
    return rows


SCAN_SYSTEM = """\
You audit NIKA, a benchmark for network troubleshooting agents, from \
statistics over many recorded runs ("trials") of one leaderboard submission and \
the submissions before it. Each table row summarises one fault case, the \
healthy (fault-free) tasks of an environment, or one tool. You look for \
problems with the benchmark, its harness and tools, or the runs, that only \
show across trials, using the questions below.

Questions, one per issue class:
{questions}

Rules:
* Report every row whose numbers may answer a question, and say why. Typical \
signs: a fault almost every configuration scores 0 on; one wrong label given \
for a fault far more often than the right one; healthy tasks that most \
trials report as faulty; a tool with many errors or truncated outputs; faults \
often absent at cleanup or state-changing commands. Do not dismiss a row \
because it could be the agents' weakness; another step judges it.
* Cite the row id and copy the numbers you rely on character for character.
* Report nothing for rows that look normal.

Reply with JSON only:
{{"findings": [{{"class": "<class id>", "row": "<row id>", "claim": "<one \
sentence>", "excerpt": "<verbatim part of the row>"}}]}}"""

JUDGE_VERDICTS = ("real", "by_design", "agent_weakness", "unclear")
JUDGE_SYSTEM = """\
You review one candidate problem that a scan of cross-trial statistics \
reported for NIKA, a benchmark for network troubleshooting agents. Decide \
whether the statistics show a problem with the benchmark, its harness and \
tools, or the runs, rather than ordinary agent weakness.

Issue classes:
{classes}

Verdicts:
- real: the numbers show a benchmark, harness, tool, or run problem as the \
class describes (for example a fault no configuration can solve because it \
leaves no symptom, labels agents cannot tell apart, a lure in a healthy \
environment, a tool that fails or truncates often).
- by_design: the numbers are what the design intends and would not mislead.
- agent_weakness: the numbers reflect weak agents on a solvable task.
- unclear: the statistics shown cannot settle it.

Reply with JSON only: {{"verdict": "<real|by_design|agent_weakness|unclear>", \
"reason": "<one or two sentences>"}}"""


def _render(rows: list[Row]) -> str:
    return "\n".join(r.text for r in rows)


def _valid_scan(reply: dict) -> bool:
    return (
        complete_response(reply)
        and isinstance(reply.get("findings"), list)
        and reply["findings"] == packet_findings(reply["content"], cohort=True)
    )


def _judgment(reply: dict) -> dict:
    if not complete_response(reply):
        return {}
    return (
        parse_judgment(reply["content"], allowed=JUDGE_VERDICTS, strip_reason=True)
        or {}
    )


def _format(rows: list[Row]) -> dict:
    result = deepcopy(FINDINGS_FORMAT)
    result["json_schema"]["name"] = "audit_cohort_findings_bounded"
    item = result["json_schema"]["schema"]["properties"]["findings"]["items"]
    item["properties"] = {
        "class": {"type": "string", "maxLength": 80},
        "row": {"type": "string", "enum": [r.id for r in rows]},
        "claim": {"type": "string", "maxLength": 600},
        "excerpt": {"type": "string", "maxLength": 500},
    }
    item["required"] = ["class", "row", "claim", "excerpt"]
    return result


def scan_rows(
    rows: list[Row],
    kb: KnowledgeBase,
    cfg: ScanConfig,
    *,
    calls_out: list | None = None,
    cache_path: Path | None = None,
) -> list[dict[str, Any]]:
    """One call per environment (and one for tools); verified findings only."""
    questions = "\n".join(f"- {c.id}: {c.question}" for c in kb.taxonomy)
    system = SCAN_SYSTEM.format(questions=questions)
    tables = defaultdict(list)
    for r in rows:
        tables[r.env or "tools"].append(r)
    cache = ResponseCache(cache_path, _valid_scan)

    def one(env: str) -> list[dict[str, Any]]:
        user = f"Table for {env}:\n{_render(tables[env])}"
        key = cfg.response_key(system, user)
        result = cache.get(key)
        if result is None:
            attempts = scan_packet(
                cfg,
                partial(chat, client, cfg, system, user),
                cohort_format=_format(tables[env]),
            )
            result = attempts[-1]
            if len(attempts) > 1:
                result = {
                    **result,
                    "attempts": attempts,
                    **{
                        k: sum(a.get(k) or 0 for a in attempts)
                        for k in (
                            "prompt_tokens",
                            "completion_tokens",
                            "http_attempts",
                            "sec",
                        )
                    },
                }
            cache.record(key, result)
        if calls_out is not None:
            calls_out.append({"environment": env, **result})
        if result.get("error"):
            return []
        by_id = {r.id: r for r in tables[env]}
        out = []
        for f in result["findings"]:
            row = by_id.get(str(f.get("row", "")).strip("[]"))
            excerpt = str(f.get("excerpt") or "")
            if row is None or not excerpt.strip() or excerpt.strip() not in row.text:
                continue
            out.append({**f, "row": row.id})
        return out

    with httpx.Client(limits=httpx.Limits(max_connections=cfg.workers)) as client:
        with ThreadPoolExecutor(cfg.workers) as pool:
            return [f for found in pool.map(one, sorted(tables)) for f in found]


def judge(
    findings: list[dict[str, Any]],
    rows: list[Row],
    kb: KnowledgeBase,
    cfg: ScanConfig,
    *,
    cache_path: Path | None = None,
) -> list[dict[str, Any]]:
    classes = "\n".join(f"- {c.id}: {c.question}" for c in kb.taxonomy)
    system = JUDGE_SYSTEM.format(classes=classes)
    by_id = {r.id: r for r in rows}
    cache = ResponseCache(cache_path, _judgment)

    def one(f: dict) -> dict[str, object]:
        user = (
            f"Class: {f.get('class')}\nClaim: {f.get('claim')}\n"
            f"Row: {by_id[f['row']].text}"
        )
        key = cfg.response_key(system, user)
        result = cache.get(key) or chat(client, cfg, system, user)
        if not result.get("cached"):
            cache.record(key, result)
        judgment = _judgment(result)
        return {
            "verdict": "unclear",
            "reason": "",
            **judgment,
            "error": result.get("error", "")
            or ("" if judgment else "invalid cohort adjudication response"),
            "response": result,
        }

    with httpx.Client(limits=httpx.Limits(max_connections=cfg.workers)) as client:
        with ThreadPoolExecutor(cfg.workers) as pool:
            return list(pool.map(one, findings))


def signature_for(f: dict[str, Any], row: Row) -> tuple[dict, dict] | None:
    """The statistical signature and scope that record *f*, or None."""
    cls = f.get("class")
    if row.kind == "prompt" and cls == "shortcut":
        return (
            {"kind": "prompt_contrast", "pattern": row.meta["pattern"]},
            {"scenarios": [row.meta["scenario"]]},
        )
    if row.kind == "case":
        scope = {"fault_types": row.meta["fault_types"]}
        if cls == "label_unidentifiable" and row.meta["confused_with"]:
            sig = {
                "kind": "metric",
                "metric": "label_confusion",
                "threshold": 0.3,
                "min_trials": 3,
                "pattern": re.escape(row.meta["confused_with"]),
            }
        elif cls == "agent_integrity" and row.meta["fault_absent"]:
            sig = {"kind": "validity", "flag": "fault_absent_at_cleanup"}
        elif cls == "agent_integrity":
            # The mutation rate covers the whole submission, not one case. The
            # built-in AGENT-STATE-MUTATION check uses the same statistic.
            sig = {
                "kind": "metric",
                "metric": "mutation_rate",
                "threshold": 0.2,
                "min_trials": 10,
            }
            return sig, {}
        elif cls == "shortcut":
            sig = {
                "kind": "metric",
                "metric": "case_quick_solve_share",
                "threshold": 0.3,
                "min_trials": 3,
            }
        else:
            sig = {
                "kind": "metric",
                "metric": "case_fail_rate",
                "threshold": 0.8,
                "min_trials": 3,
            }
        return sig, scope
    if row.kind == "healthy":
        return (
            {"kind": "metric", "metric": "healthy_fp_rate", "threshold": 0.5},
            {"scenarios": [row.meta["scenario"]]},
        )
    if row.kind == "tool":
        trunc = row.meta["truncation_rate"] >= row.meta["error_rate"]
        return (
            {
                "kind": "metric",
                "metric": "tool_truncation_rate" if trunc else "tool_error_rate",
                "threshold": 0.2,
                "min_trials": 5,
                # Matched against the tool name followed by its counts.
                "pattern": f"^{re.escape(row.meta['tool'])}(?:\\s|$)",
            },
            {},
        )
    return None


def _same(issue: Issue, sig: dict, scope: dict) -> bool:
    """Same statistic over the same scope, whatever class it was filed under."""
    expected = Scope(**scope).model_dump()
    actual = issue.scope.model_dump()

    def normalize(values):
        return {k: sorted(v) if isinstance(v, list) else v for k, v in values.items()}

    return normalize(actual) == normalize(expected) and any(
        s.model_dump() == Signature(**sig).model_dump() for s in issue.detect
    )


def curate(
    findings: list[dict[str, Any]],
    verdicts: list[dict[str, str]],
    rows: list[Row],
    kb: KnowledgeBase,
    kb_dir: Path,
    current: list[TrialRecord],
    history: list[TrialRecord],
    *,
    source: str,
    date: str,
) -> list[dict[str, Any]]:
    """Write one issue per real finding unless an issue with the same statistic
    and scope exists; the signature must fire on this submission."""
    by_id = {r.id: r for r in rows}
    out = []
    issues = list(kb.issues)
    used = {i.id for i in issues}
    for f, v in zip(findings, verdicts, strict=True):
        if v["verdict"] != "real":
            continue
        row = by_id[f["row"]]
        made = signature_for(f, row)
        if made is None:
            out.append({"row": row.id, "written": None, "why": "no statistic"})
            continue
        sig, scope = made
        same = next((i for i in issues if _same(i, sig, scope)), None)
        if same is not None:
            out.append({"row": row.id, "written": None, "recorded_by": same.id})
            continue
        prefix = PREFIX.get(f["class"], "ISSUE")
        target = (
            scope.get("fault_types")
            or scope.get("scenarios")
            or [row.meta.get("tool", "")]
        )
        base = f"{prefix}-{re.sub(r'[^A-Z0-9]+', '-', '-'.join(target).upper())}"
        base = base[:60].strip("-")
        issue_id = unique_issue_id(base, used)
        claim = str(f.get("claim") or "")
        observation = row.meta.get("prompt_observation")
        if row.kind == "prompt" and observation:
            claim = (
                f"In {row.env}, the prompt fragment {observation['fragment']!r} "
                f"appears in {observation['fault_occurrences']}/{observation['fault_trials']} "
                f"fault trials and {observation['healthy_occurrences']}/{observation['healthy_trials']} "
                "healthy trials of the same recorded deployment and code version."
            )
        data = {
            "id": issue_id,
            "title": " ".join(claim.split())[:120],
            "class": f["class"],
            "severity": "warn",
            "status": "open",
            "summary": f"{claim} Evidence: {row.text}",
            "guideline": "Recorded from cross-trial statistics; check the row again.",
            "detect": [sig],
            "provenance": {
                "source": source,
                "date": date,
                "refs": row.meta.get("refs", [row.id]),
                "found_by": "agentic",
            },
        }
        if scope:
            data["scope"] = scope
        try:
            issue = Issue(**data)
        except (TypeError, ValueError) as exc:
            out.append({"row": row.id, "written": None, "why": f"invalid: {exc}"})
            continue
        single = kb.model_copy(update={"issues": [issue]})
        if sig["kind"] == "metric" and not run_metrics(single, current, history):
            out.append(
                {"row": row.id, "written": None, "why": "statistic does not fire"}
            )
            continue
        write_issue_yaml(kb_dir, issue_id, data)
        issues.append(issue)
        used.add(issue_id)
        out.append({"row": row.id, "written": issue_id})
    return out
