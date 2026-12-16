"""Audit one submission end to end: audit, scan, group, adjudicate, curate.

1. The deterministic audit runs the knowledge base (built-in checks and
   learned issues) over every trial.
2. The scan asks every trial the issue-class questions (LLM, parallel).
3. Findings are grouped across trials.
4. Groups whose excerpts a learned issue's signature matches (within the
   issue's scope), or that an issue identifying the instance (a state-changing
   command, a tool outside the policy) fires on at a cited step, are recorded; the rest are adjudicated (LLM, one
   call per group).
5. Groups judged real become issue files (deterministic curation), unless a
   recorded issue's text signature already matches their evidence.
6. Cross-trial issues: per-environment tables of cases, healthy tasks, and
   tools are read with the same questions; real findings become issues with
   statistical signatures (``nika.audit.cohort_audit``).

Every intermediate result is written to *workdir*, so a step can be inspected
or resumed. The issue files land in ``<kb_dir>/issues`` for a maintainer to
review.

A group's verdict does not depend on the memory, and neither does the scan
when its packets carry only the built-in checks' hits. An experiment replaying
many submissions can therefore compute both for all of them in parallel first
and pass them in as *precomputed*; only the memory-dependent steps (recorded
check and curation) then run in order. Failed model attempts remain in the
call journals; a rerun reuses successful results and retries failed work.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from threading import Lock
from typing import Any, Required, TypedDict

from nika.audit.adjudicate import (
    adjudicate_groups,
    group_prompt,
    system_prompt,
    valid_verdict,
)
from nika.audit.aggregate import group_findings
from nika.audit.boundary import audit_boundaries
from nika.audit.brief import audit_briefs
from nika.audit.capture import audit_captures
from nika.audit.cohort_audit import (
    build_rows,
    judge,
    prompt_rows,
    scan_rows,
)
from nika.audit.cohort_audit import curate as curate_cohort
from nika.audit.contracts import audit_contracts
from nika.audit.curate import covered_by_signature, curate_group, recorded_by
from nika.audit.curate_validate import validate_group
from nika.audit.kb import KnowledgeBase, load_kb
from nika.audit.normalization import audit_normalizations
from nika.audit.responses import (
    ResponseCache,
    append_call,
    read_cache,
    read_calls,
    token_counts,
)
from nika.audit.runner import AuditInput, audit_trajectories, write_report
from nika.audit.scan import ScanConfig, chunks, scan_trials
from nika.audit.scan import system_prompt as scan_system_prompt
from nika.audit.trace import Trial


def _align(verdicts: list, results: list) -> list:
    """Curation results line up with the findings judged real, in order."""
    it = iter(results)
    return [next(it) if v["verdict"] == "real" else None for v in verdicts]


# Signature kinds that identify one instance at its step (a state-changing
# command, a tool outside the policy). An issue of these kinds records a group
# at that step; text checks only find a shape, so a group they fire on may
# still be a specific issue worth its own file.
_INSTANCE_KINDS = {"mutation", "tool_policy"}


def _exact(issue) -> bool:
    return any(s.kind in _INSTANCE_KINDS for s in issue.detect)


def worth_judging(group: dict[str, Any], samples: int) -> bool:
    """Adjudicate a group seen in two or more trials, or by two or more scans.

    A single scan of a single trial is mostly noise; on the labelled
    submissions this rule kept 40% of the groups and nearly all the reference
    issues they reached.
    """
    if group.get("confirmation") and group.get("counterfactuals"):
        return True
    seen_by = group.get("sample_agreement", 0.0) * max(1, samples)
    # sample_agreement is rounded to two decimals.
    return group.get("trials", 0) >= 2 or seen_by >= 2 - 0.05


def _verdicts(path, groups, todo, trials, kb, cfg) -> list[dict[str, Any]]:
    """Verdicts for the groups in *todo*, cached in *path* by group content."""

    if not todo:
        return []

    system = system_prompt(kb)

    cache = ResponseCache(path, valid_verdict)
    cached = cache.data
    keys = {i: cfg.response_key(system, group_prompt(groups[i], trials)) for i in todo}
    missing = [i for i in todo if keys[i] not in cached]

    def persist(index: int, verdict: dict) -> None:
        cache.record(keys[missing[index]], verdict, write_empty=True)

    if not missing:
        return [cached[keys[i]] for i in todo]
    judged = adjudicate_groups(
        [groups[i] for i in missing], trials, kb, cfg, on_result=persist
    )
    fresh = dict(zip(missing, judged, strict=True))
    return [cached.get(keys[i]) or fresh[i] for i in todo]


def _scans(
    path: Path, trials: list[Trial], kb, cfg: ScanConfig, hits: dict
) -> list[dict]:
    """Retain scan attempts and retry only failed or interrupted matching work."""
    digest = hashlib.sha256(
        json.dumps(
            [
                "final-response-only",
                scan_system_prompt(kb),
                cfg.command,
                cfg.base_url,
                cfg.model,
                cfg.temperature,
                cfg.max_tokens,
                cfg.thinking,
                cfg.chunk_chars,
            ]
        ).encode()
    )
    # Hash and send the same packets. Citation checks use the steps that
    # produced those packets, even when a review takes hours.
    packets = []
    for trial in trials:
        pieces = chunks(trial, hits.get(trial.trial_id, []), cfg.chunk_chars)
        digest.update(json.dumps([trial.trial_id, pieces]).encode())
        packets.append((trial, pieces))
    identity = {"fingerprint": digest.hexdigest()}
    source = path.with_name(path.stem + "-source.json")
    calls = path.with_name(path.stem + "-calls.jsonl")
    matching = read_cache(source) == identity
    if not matching:
        path.unlink(missing_ok=True)
        calls.write_text("")
        source.write_text(json.dumps(identity) + "\n")
    expected = [(t.trial_id, s) for t in trials for s in range(cfg.samples)]
    expected_set = set(expected)
    records = {}

    def remember(record: dict) -> None:
        key = (record["trial"], record["sample"])
        previous = records.get(key)
        if previous and previous["errors"]:
            record = dict(record)
            for field in (
                "requests",
                "http_attempts",
                "prompt_tokens",
                "completion_tokens",
                "truncated",
                "sec",
            ):
                record[field] = (previous.get(field) or 0) + (record.get(field) or 0)
            record["sec"] = round(record["sec"], 1)
            record["failed_responses"] = previous.get(
                "failed_responses", []
            ) + record.get("failed_responses", [])
            record["recovered_errors"] = previous.get(
                "recovered_errors", []
            ) + record.get("recovered_errors", [])
            if not record["errors"]:
                record["recovered_errors"] += previous["errors"]
        records[key] = record

    if calls.is_file():
        for record in read_calls(calls):
            if (record["trial"], record["sample"]) in expected_set:
                remember(record)
    done = {key for key, record in records.items() if not record["errors"]}
    for key in done:
        records[key] = {**records[key], "cached": True}
    lock = Lock()

    def persist(record: dict) -> None:
        with lock:
            append_call(calls, record)
            print(
                f"Trial scan {record['trial']}, sample {record['sample'] + 1}: "
                f"{len(record['errors'])} errors.",
                file=sys.stderr,
                flush=True,
            )

    fresh = scan_trials(packets, kb, cfg, done=done, on_result=persist)
    for record in fresh:
        remember(record)
    result = [records[key] for key in expected]
    path.write_text("".join(json.dumps(r) + "\n" for r in result))
    return result


class ReviewReplay(TypedDict, total=False):
    records: Required[list[dict]]
    verdicts: Required[list[dict]]
    cohort: list[dict]
    validation: dict
    boundaries: list[dict]
    briefs: list[dict]
    contracts: list[dict]


def _reuse_cohort(rows, reuse: list[dict]):
    # Table findings and verdicts from an earlier run of the same
    # order; findings whose row changed are dropped.
    texts = {r.id: r.text for r in rows}
    # Failed judge calls are not reused, so their findings are dropped.
    kept = [
        c
        for c in reuse
        if not c.get("error")
        and isinstance(c.get("reason"), str)
        and c["reason"].strip()
        and c["excerpt"].strip() in texts.get(c["row"], "")
    ]
    found = [{k: c[k] for k in ("class", "row", "claim", "excerpt")} for c in kept]
    verdicts_c = [
        {"verdict": c["verdict"], "reason": c.get("reason", "")} for c in kept
    ]
    return found, verdicts_c


@dataclass(frozen=True)
class _Review:
    """A single submission's immutable inputs and cache locations."""

    kb: KnowledgeBase
    kb_dir: Path
    workdir: Path
    source: str
    adjudicate: ScanConfig | None
    repo: Path | None
    replay: ReviewReplay | None

    def scans(
        self, trials: list[Trial], hits: dict, scan: ScanConfig | None
    ) -> tuple[list[dict], int]:
        if self.replay is not None:
            return self.replay["records"], 0
        if scan is None:
            raise ValueError(
                "trial review needs a scan configuration or precomputed records"
            )
        path = self.workdir / "scan.jsonl"
        records = _scans(path, trials, self.kb, scan, hits)
        retries = (
            sum(bool(r["errors"]) for r in records)
            if scan.command and scan.retries
            else 0
        )
        if retries:
            records = _scans(path, trials, self.kb, scan, hits)
        return records, retries

    def learned(self, kb: KnowledgeBase):
        return [
            i for i in kb.issues if (self.kb_dir / "issues" / f"{i.id}.yaml").is_file()
        ]

    def normalize(self, groups, trials, learned):
        if self.repo is None or self.adjudicate is None:
            return None
        probes = audit_normalizations(
            groups,
            trials,
            self.kb,
            learned,
            self.repo,
            self.adjudicate,
            self.workdir / "normalization",
        )
        calls = [
            call
            for record in probes["records"]
            if not record["image_review"].get("cached")
            for call in record["image_review"]["calls"]
        ]
        return {
            "candidates": probes["candidates"],
            "applied": probes["confirmed_groups"],
            "errors": sum(bool(r.get("error")) for r in probes["records"]),
            "calls": len(calls),
            "tokens": token_counts(calls),
        }

    def pending(self, groups, trials, learned, records, hits) -> list[int]:
        exact = {i.id: i.issue_class for i in self.kb.issues if _exact(i)}
        for g in groups:
            g["recorded_by"] = recorded_by(g, hits, exact) or covered_by_signature(
                g, learned, trials, kb=self.kb, repo=self.repo
            )
        samples = max((r.get("sample", 0) for r in records), default=0) + 1
        return [
            i
            for i, g in enumerate(groups)
            if not g["recorded_by"] and worth_judging(g, samples)
        ]

    def adjudicate_groups(
        self, groups: list[dict], todo: list[int], trials: dict[str, Trial]
    ) -> list[dict]:
        if not todo:
            return []
        if self.replay is None:
            if self.adjudicate is None:
                raise ValueError("unrecorded groups need an adjudicator")
            verdicts = _verdicts(
                self.workdir / "verdicts.json",
                groups,
                todo,
                trials,
                self.kb,
                self.adjudicate,
            )
        else:
            verdicts = [self.replay["verdicts"][i] for i in todo]
            confirmed = [j for j, i in enumerate(todo) if groups[i].get("confirmation")]
            if confirmed:
                if self.adjudicate is None:
                    raise ValueError("controlled confirmations need an adjudicator")
                refreshed = _verdicts(
                    self.workdir / "confirmation-verdicts.json",
                    groups,
                    [todo[j] for j in confirmed],
                    trials,
                    self.kb,
                    self.adjudicate,
                )
                for j, verdict in zip(confirmed, refreshed, strict=True):
                    verdicts[j] = verdict
        for i, v in zip(todo, verdicts, strict=True):
            groups[i]["verdict"] = v["verdict"]
            groups[i]["verdict_reason"] = v["reason"]
            if groups[i].get("confirmation") and v["verdict"] == "real":
                groups[i]["original_claim"] = groups[i]["claim"]
                groups[i]["claim"] = v["reason"]
                groups[i]["other_claims"] = []
        return verdicts

    def curate(self, groups, trials) -> list[str]:
        written = []
        fresh = self.kb
        learned = self.learned(fresh)
        for g in groups:
            if g.get("verdict") != "real":
                continue
            if fresh is None:
                fresh = load_kb(self.kb_dir)
                learned = self.learned(fresh)
            same = covered_by_signature(g, learned, trials, kb=fresh, repo=self.repo)
            if same:
                g["curation"] = {"written": None, "recorded_by": same}
                continue
            result = curate_group(
                g,
                trials,
                fresh,
                self.kb_dir,
                source=self.source,
                date=date.today().isoformat(),
            )
            if (
                self.adjudicate is not None
                and not result.get("written")
                and result.get("why", "").startswith("signature too generic:")
            ):
                prior = result
                result = validate_group(
                    g,
                    trials,
                    fresh,
                    self.kb_dir,
                    self.workdir / "curation-validation",
                    self.adjudicate,
                    source=self.source,
                    date=date.today().isoformat(),
                    precomputed=self.replay.get("validation") if self.replay else None,
                )
                result["original_rejection"] = prior["why"]
            g["curation"] = result
            if result["written"]:
                written.append(result["written"])
                fresh = None
        return written

    def cohort(self, data: AuditInput, current, history, report) -> dict:
        reuse = self.replay.get("cohort") if self.replay else None
        cohort_calls = []
        if reuse is None and self.adjudicate is None:
            return {"findings": 0, "real": 0, "written": []}
        rows = build_rows(current, history, report) + prompt_rows(data.trials)
        if self.adjudicate is not None and reuse is None:
            # Like the trial scan, the table scan only reports; the judge reasons.
            found = scan_rows(
                rows,
                self.kb,
                replace(self.adjudicate, thinking=False, max_tokens=8192),
                calls_out=cohort_calls,
                cache_path=self.workdir / "cohort-scan-cache.json",
            )
            verdicts_c = judge(
                found,
                rows,
                self.kb,
                self.adjudicate,
                cache_path=self.workdir / "cohort-judge-cache.json",
            )
            (self.workdir / "cohort-scan.json").write_text(
                json.dumps(cohort_calls, indent=1) + "\n"
            )
        else:
            found, verdicts_c = _reuse_cohort(rows, reuse or [])
        results = curate_cohort(
            found,
            verdicts_c,
            rows,
            load_kb(self.kb_dir),
            self.kb_dir,
            current,
            history,
            source=self.source,
            date=date.today().isoformat(),
        )
        (self.workdir / "cohort.json").write_text(
            json.dumps(
                [
                    {**f, **v, "curation": r}
                    for f, v, r in zip(
                        found, verdicts_c, _align(verdicts_c, results), strict=True
                    )
                ],
                indent=1,
            )
            + "\n"
        )
        return {
            "findings": len(found),
            "real": sum(v["verdict"] == "real" for v in verdicts_c),
            "written": [r["written"] for r in results if r.get("written")],
            "scan_errors": sum(bool(c.get("error")) for c in cohort_calls),
            "judge_errors": sum(bool(v.get("error")) for v in verdicts_c),
            "cached_scans": sum(bool(c.get("cached")) for c in cohort_calls),
            "cached_judgments": sum(
                bool(v.get("response", {}).get("cached")) for v in verdicts_c
            ),
            "scan_tokens": token_counts(cohort_calls),
        }

    def source_checks(self, data: AuditInput, timings: dict[str, float]) -> dict:
        if self.repo is None:
            return {}
        source_checks = {}
        for name, run_check in (
            ("contracts", audit_contracts),
            ("briefs", audit_briefs),
            ("boundaries", audit_boundaries),
        ):
            t0 = time.time()
            result = run_check(
                data.trials,
                self.repo,
                self.kb_dir,
                self.workdir / f"{name}-cache.json",
                self.adjudicate,
                source=self.source,
                date=date.today().isoformat(),
                precomputed=self.replay.get(name) if self.replay else None,
            )
            source_checks[name] = result
            timings[name] = round(time.time() - t0, 1)
        if self.adjudicate is not None:
            t0 = time.time()
            source_checks["captures"] = audit_captures(
                data.trials,
                self.repo,
                self.kb_dir,
                self.workdir / "captures",
                self.adjudicate,
                source=self.source,
                date=date.today().isoformat(),
            )
            timings["captures"] = round(time.time() - t0, 1)
        return source_checks


def review_submission(
    data: AuditInput,
    kb_dir: Path,
    workdir: Path,
    *,
    scan: ScanConfig | None,
    adjudicate: ScanConfig | None,
    history: list | None = None,
    repo: Path | None = None,
    records_out: list | None = None,
    precomputed: ReviewReplay | None = None,
) -> dict[str, Any]:
    """*precomputed*, when given, holds ``records`` (scan output) and
    ``verdicts`` (one per group, in ``group_findings`` order), and optionally
    ``cohort`` (the ``cohort.json`` of an earlier run of the same order)."""
    workdir.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}
    t0 = time.time()
    kb = load_kb(kb_dir)
    current: list = []
    source = f"submission audit of {data.package['slug']}"
    history = list(history or [])
    report = audit_trajectories(
        data, kb=kb, history=history, records_out=current, repo=repo
    )
    if records_out is not None:
        records_out.extend(current)
    write_report(report, workdir / "audit.json")
    timings["audit"] = round(time.time() - t0, 1)

    t0 = time.time()
    review = _Review(kb, kb_dir, workdir, source, adjudicate, repo, precomputed)
    records, retried_scans = review.scans(data.trials, report.get("trials", {}), scan)
    timings["scan"] = round(time.time() - t0, 1)

    trials = {t.trial_id: t for t in data.trials}
    groups = group_findings(records, trials)
    learned = review.learned(kb)
    t0 = time.time()
    automatic = review.normalize(groups, trials, learned)
    if automatic is not None:
        timings["normalization"] = round(time.time() - t0, 1)
    todo = review.pending(groups, trials, learned, records, report.get("trials", {}))

    t0 = time.time()
    verdicts = review.adjudicate_groups(groups, todo, trials)
    timings["adjudicate"] = round(time.time() - t0, 1)

    t0 = time.time()
    written = review.curate(groups, trials)
    timings["curate"] = round(time.time() - t0, 1)
    (workdir / "groups.json").write_text(json.dumps(groups, indent=1) + "\n")

    t0 = time.time()
    cohort = review.cohort(data, current, history, report)
    written.extend(cohort["written"])
    timings["cohort"] = round(time.time() - t0, 1)
    source_checks = review.source_checks(data, timings)
    for check in source_checks.values():
        written.extend(check["written"])
    findings = [f for r in records for f in r["findings"]]
    return {
        "submission": data.package["slug"],
        "trials": len(trials),
        "cached_scans": sum(bool(r.get("cached")) for r in records),
        "retried_scans": retried_scans,
        "findings": len(findings),
        "supported": sum(f["citation_status"] == "supported" for f in findings),
        "groups": len(groups),
        "recorded": sum(bool(g["recorded_by"]) for g in groups),
        "adjudicated": len(todo),
        "real": sum(g.get("verdict") == "real" for g in groups),
        "written": written,
        "cohort": cohort,
        "contracts": source_checks.get("contracts"),
        "briefs": source_checks.get("briefs"),
        "boundaries": source_checks.get("boundaries"),
        "captures": source_checks.get("captures"),
        "automatic_confirmations": automatic,
        "curation_validation": {
            "calls": sum(
                g.get("curation", {}).get("validation_calls", 0) for g in groups
            ),
            "errors": sum(
                bool(g.get("curation", {}).get("validation_error")) for g in groups
            ),
            "tokens": [
                sum(
                    g.get("curation", {}).get("validation_tokens", [0, 0])[i]
                    for g in groups
                )
                for i in range(2)
            ],
        },
        # Failed LLM calls: trial scans and adjudications.
        "errors": [
            sum(bool(r["errors"]) for r in records),
            sum(bool(v.get("error")) for v in verdicts),
        ],
        "not_written": sum(
            1 for g in groups if g.get("curation") and not g["curation"]["written"]
        ),
        "scan_tokens": token_counts(records),
        "adjudicate_tokens": [
            sum(v["tokens"][0] for v in verdicts),
            sum(v["tokens"][1] for v in verdicts),
        ],
        "timings": timings,
    }
