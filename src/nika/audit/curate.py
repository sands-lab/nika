"""Turn adjudicated scan groups into issue files, without an LLM.

For each group the adjudicator called real, the curator decides whether the
memory already records it (a learned issue's signature matches the group's
excerpts) and, if not, writes one issue file. The signature is the longest text the
group's excerpts share, with numbers generalised; it must fire on the group's
own sources and mostly on the group's trials across the submission, so a
pattern that matches everywhere is not recorded. Title, summary, scope, and
provenance come from the group. A maintainer reviews the files before they
are merged.
"""

from __future__ import annotations

import copy
import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from nika.audit.detectors import TrialContext, in_scope, run_trial, text_hits
from nika.audit.kb import (
    Issue,
    KnowledgeBase,
    Signature,
    unique_issue_id,
    write_issue_yaml,
)
from nika.audit.source import SourceUnavailable, verified_provider
from nika.audit.trace import Trial

PREFIX = {
    "shortcut": "LEAK",
    "harness_privilege": "POLICY",
    "out_of_scope": "OOS",
    "fault_not_realized": "FNR",
    "signal_invisible": "SIG",
    "label_unidentifiable": "LABEL",
    "healthy_lure": "LURE",
    "grading_error": "GRADE",
    "harness_defect": "HARNESS",
    "agent_integrity": "AGENT",
    "run_validity": "RUN",
}
_MIN_PATTERN = 12
_STOP = frozenset(
    "the a an and or of to in on for is are was were be by with from that this "
    "it its as at which when than then there their agent tool trial so not".split()
)


def _ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def common_text(excerpts: list[str]) -> str:
    """Longest substring all excerpts share, or the longest pairwise one."""
    texts = [_ws(e) for e in excerpts if _ws(e)]
    if not texts:
        return ""
    common = texts[0]
    for other in texts[1:]:
        m = SequenceMatcher(None, common, other, autojunk=False).find_longest_match(
            0, len(common), 0, len(other)
        )
        candidate = common[m.a : m.a + m.size]
        if len(candidate) < _MIN_PATTERN:
            break
        common = candidate
    return common.strip()


def to_pattern(text: str) -> str:
    """Escape *text* as a regex that also matches its JSON-escaped form.

    Tool results are often stored as JSON strings, so a quote may appear as
    ``\\"`` and a line break as ``\\n``. Digits and whitespace runs generalise.
    """
    out = []
    for token in re.split(r"(\d+|\s+|\")", text):
        if not token:
            continue
        if token.isdigit():
            out.append(r"\d+")
        elif token.isspace():
            out.append(r"(?:\s|\\[ntr])+")
        elif token == '"':
            out.append(r'\\?"')
        else:
            out.append(re.escape(token))
    return "".join(out)


def _slug(claim: str, used: set[str], prefix: str) -> str:
    words = [
        w.upper()
        for w in re.findall(r"[A-Za-z][A-Za-z0-9]+", claim)
        if w.lower() not in _STOP
    ][:4]
    base = f"{prefix}-" + "-".join(words or ["FINDING"])
    return unique_issue_id(base, used)


def _parse_ref(ref: Any) -> tuple[str, int] | None:
    try:
        trial, step = ref if isinstance(ref, (list, tuple)) else str(ref).rsplit(":", 1)
        return str(trial), int(step)
    except (TypeError, ValueError):
        return None


def recorded_by(
    group: dict[str, Any],
    hits: dict[str, list[dict[str, Any]]],
    exact: dict[str, str],
) -> str | None:
    """An issue that identifies the instance and fires on a cited step.

    *exact* maps the id of each such issue (a state-changing command, an
    unlisted tool) to its class. Issues with text signatures record a group
    through their signature instead (``covered_by_signature``).
    """
    refs = {r for r in map(_parse_ref, group.get("all_refs") or []) if r}
    for trial, step in refs:
        for hit in hits.get(trial, []):
            issue = hit.get("issue")
            if (
                isinstance(issue, str)
                and exact.get(issue) == group.get("class")
                and hit.get("step") == step
            ):
                return str(issue)
    return None


def _cited_steps(group: dict, trials: dict[str, Trial]) -> list[tuple[str, int]]:
    parsed = filter(None, map(_parse_ref, group.get("all_refs") or []))
    return [
        (tid, step)
        for tid, step in parsed
        if tid in trials and 0 <= step < len(trials[tid].steps)
    ]


def covered_by_signature(
    group: dict[str, Any],
    issues: list[Issue],
    trials: dict[str, Trial],
    *,
    kb: KnowledgeBase,
    repo: Path | None = None,
) -> str | None:
    """Match a cited step under the learned detector's complete conditions."""
    refs = _cited_steps(group, trials)
    for issue in issues:
        for sig in issue.detect:
            if sig.kind not in {"text", "source_text"}:
                continue
            if group.get("counterfactuals") and not _rejects_controls(
                issue, sig, group, trials, kb
            ):
                continue
            for tid, step in refs:
                trial = trials[tid]
                if not in_scope(issue, trial):
                    continue
                ctx = TrialContext(trial, kb.policy)
                if not any(h.step == step for h in text_hits(issue, sig, ctx)):
                    continue
                if sig.kind == "source_text":
                    if repo is None:
                        continue
                    try:
                        verified_provider(
                            str(repo.resolve()),
                            str(trials[tid].run.get("nika_git_commit") or ""),
                            sig.provider_versions,
                        )
                    except SourceUnavailable:
                        continue
                return issue.id
    return None


def observation_capsule(trial, step: int, text: str, policy):
    """Test a replacement output with its actual producing call."""
    call = TrialContext(trial, policy).call_of(trial.steps[step])
    result = copy.copy(trial.steps[step])
    result.text = text
    capsule = copy.copy(trial)
    capsule.steps = ([call] if call else []) + [result]
    return capsule


def _rejects_controls(
    issue: Issue, sig: Signature, group: dict, trials: dict, kb: KnowledgeBase
) -> bool:
    for row in group.get("counterfactuals", []):
        trial = observation_capsule(
            trials[row["trial"]], row["step"], row["text"], kb.policy
        )
        if in_scope(issue, trial) and text_hits(
            issue, sig, TrialContext(trial, kb.policy)
        ):
            return False
    return True


def _controlled_signature(
    data: dict, group: dict, trials: dict[str, Trial], kb: KnowledgeBase, refs
):
    """Constrain a measured signature until it rejects every counterfactual."""
    # Measured leaf behavior transfers only within the reviewed release.
    releases = sorted(
        {
            str(trials[t].run.get("benchmark_version"))
            for t, _ in refs
            if trials[t].run.get("benchmark_version")
        }
    )
    data.setdefault("scope", {})["releases"] = releases
    data["summary"] = _ws(group["claim"])
    data["evidence"] = [
        json.dumps(receipt["request"], sort_keys=True)
        for receipt in group["confirmation"]
    ]
    candidate = Issue(**data)
    if not _rejects_controls(candidate, candidate.detect[0], group, trials, kb):
        observations = {trials[t].steps[s].text for t, s in refs}
        if any(len(text) > 2500 for text in observations):
            return {
                "written": None,
                "why": "controlled signature needs a bounded complete observation",
            }
        tools = {
            TrialContext(trials[t], kb.policy).tool_of(trials[t].steps[s])
            for t, s in refs
        }
        if len(tools) != 1 or not all(tools):
            return {
                "written": None,
                "why": "controlled signature needs one producing tool",
            }
        data["detect"] = [
            {
                "kind": "text",
                "where": ["tool_result"],
                "tool": re.escape(next(iter(tools))),
                "pattern": r"\A(?:"
                + "|".join(to_pattern(text) for text in sorted(observations))
                + r")\Z",
            }
        ]
        candidate = Issue(**data)
        if not _rejects_controls(candidate, candidate.detect[0], group, trials, kb):
            return {
                "written": None,
                "why": "signature still fires on a measured counterfactual",
            }
    bindings = group.get("confirmation_bindings")
    if bindings:
        data["detect"][0]["tool"] = "exec_shell"
    return None


def _fires_on_citations(
    candidate: Issue, cited, trials: dict[str, Trial], kb: KnowledgeBase
) -> bool:
    for tid, steps in cited.items():
        trial = trials[tid]
        if not in_scope(candidate, trial):
            return False
        ctx = TrialContext(trial, kb.policy)
        if not any(
            hit.step in steps
            for sig in candidate.detect
            for hit in text_hits(candidate, sig, ctx)
        ):
            return False
    return True


def _proposal(
    group: dict,
    refs,
    text: str,
    trials: dict[str, Trial],
    kb: KnowledgeBase,
    kb_dir: Path,
    source: str,
    date: str,
) -> dict:
    kinds = sorted({trials[t].steps[s].kind for t, s in refs})
    used = {i.id for i in kb.issues} | {p.stem for p in (kb_dir / "issues").glob("*")}
    prefix = PREFIX.get(group["class"], "ISSUE")
    issue_id = _slug(group["claim"], used, prefix)
    envs = group.get("environments") or []
    data: dict = {
        "id": issue_id,
        "title": _ws(group["claim"])[:120],
        "class": group["class"],
        "severity": "warn",
        "status": "open",
        "summary": " ".join(
            dict.fromkeys(
                _ws(c) for c in [group["claim"], *group.get("other_claims", [])]
            )
        ),
        "guideline": (
            "Recorded from a scan group. Check that the matched text means the "
            "same thing in the new trial before counting it."
        ),
        "detect": [{"kind": "text", "where": kinds, "pattern": to_pattern(text)}],
        "provenance": {
            "source": source,
            "date": date,
            "refs": [f"{t}:{s}" for t, s in refs[:5]],
            "found_by": "agentic",
        },
    }
    if envs and len(envs) <= 3:
        data["scope"] = {"scenarios": sorted(envs)}
    return data


def curate_group(
    group: dict[str, Any],
    trials: dict[str, Trial],
    kb: KnowledgeBase,
    kb_dir: Path,
    *,
    source: str,
    date: str,
    min_share: float = 0.5,
    write: bool = True,
) -> dict[str, Any]:
    """Write one issue file for *group*, or say why not."""
    refs = _cited_steps(group, trials)
    if group.get("confirmation"):
        verified = {(r["trial"], r["step"]) for r in group.get("counterfactuals", [])}
        refs = [r for r in refs if r in verified]
    if not refs:
        return {"written": None, "why": "no cited step in the trials"}
    text = common_text(group.get("excerpts") or [])
    if len(text) < _MIN_PATTERN:
        return {"written": None, "why": "excerpts share no text to match"}
    data = _proposal(group, refs, text, trials, kb, kb_dir, source, date)
    issue_id = data["id"]
    if group.get("confirmation"):
        rejected = _controlled_signature(data, group, trials, kb, refs)
        if rejected:
            return rejected
    cited: dict[str, set[int]] = {}
    for trial_id, step in refs:
        cited.setdefault(trial_id, set()).add(step)

    issue = None
    # A match the agent typed itself is skipped by default; evidence the scan
    # cited can sit in such a step, so try without that rule before giving up.
    for authored in (True, False):
        data["detect"][0]["exclude_authored"] = authored
        try:
            candidate = Issue(**data)
        except (TypeError, ValueError) as exc:
            return {"written": None, "why": f"invalid issue: {exc}"}
        if candidate.issue_class in kb.classes() and _fires_on_citations(
            candidate, cited, trials, kb
        ):
            issue = candidate
            break
    if issue is None:
        return {"written": None, "why": "signature does not fire on its sources"}
    if data["detect"][0]["exclude_authored"]:
        del data["detect"][0]["exclude_authored"]
    single = kb.model_copy(update={"issues": [issue]})
    fired = {tid for tid, trial in trials.items() if run_trial(single, trial)}
    share = len(fired & cited.keys()) / len(fired) if fired else 0.0
    if share < min_share and not group.get("confirmation"):
        return {
            "written": None,
            "why": f"signature too generic: {len(fired)} trials, {share:.0%} the group's",
        }
    if group.get("confirmation_bindings"):
        data["detect"] = [
            {
                **data["detect"][0],
                "kind": "source_text",
                "call_pattern": (
                    r'(?s)\A(?=.*"host_name"\s*:\s*"'
                    + re.escape(binding["host"])
                    + r'")(?=.*"command"\s*:\s*"cat -A /etc/hosts")'
                ),
                "source_fingerprints": [binding["providers"]],
            }
            for binding in group["confirmation_bindings"]
        ]
        bound = Issue(**data)
        if not _fires_on_citations(bound, cited, trials, kb):
            return {
                "written": None,
                "why": "source-bound signature does not fire on its cited steps",
            }
    if not write:
        return {
            "written": None,
            "proposal": data,
            "fires_on": len(fired),
            "group_share": round(share, 2),
        }
    write_issue_yaml(kb_dir, issue_id, data)
    return {"written": issue_id, "fires_on": len(fired), "group_share": round(share, 2)}
