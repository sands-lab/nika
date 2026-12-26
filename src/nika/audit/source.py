"""Read immutable source evidence at a trajectory's recorded commit."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import httpx

from nika.audit.detectors import TrialContext, in_scope, text_hits
from nika.audit.kb import Issue, KnowledgeBase, load_kb
from nika.audit.responses import DictCache, token_counts
from nika.audit.scan import ScanConfig, chat, complete_response, response_object
from nika.audit.trace import Trial


class SourceUnavailable(ValueError):
    pass


def _git(repo: str, *args: str, allow_no_match: bool = False) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, timeout=20
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise SourceUnavailable("source repository unavailable") from exc
    if result.returncode and not (allow_no_match and result.returncode == 1):
        raise SourceUnavailable("recorded source unavailable")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError as exc:
        raise SourceUnavailable("source is not UTF-8 text") from exc


@lru_cache(maxsize=256)
def source_files(repo: str, commit: str) -> tuple[str, ...]:
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit or ""):
        raise SourceUnavailable("recorded commit is not an immutable hash")
    return tuple(_git(repo, "ls-tree", "-r", "--name-only", commit).splitlines())


@lru_cache(maxsize=512)
def read_source(repo: str, commit: str, path: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit or ""):
        raise SourceUnavailable("recorded commit is not an immutable hash")
    return _git(repo, "show", f"{commit}:{path}")


@lru_cache(maxsize=512)
def source_hash(repo: str, commit: str, path: str) -> str:
    return hashlib.sha256(read_source(repo, commit, path).encode()).hexdigest()


@lru_cache(maxsize=512)
def verified_provider(
    repo: str,
    commit: str,
    fingerprints: tuple[tuple[tuple[str, str], ...], ...],
) -> bool:
    """Require an unchanged provider reviewed at an immutable source commit."""
    source_files(repo, commit)
    for fingerprint in fingerprints:
        try:
            if all(source_hash(repo, commit, p) == h for p, h in fingerprint):
                return True
        except SourceUnavailable:
            continue
    raise SourceUnavailable("provider changed; source review required")


@lru_cache(maxsize=512)
def source_absent(
    repo: str,
    commit: str,
    glob: str,
    fingerprints: tuple[tuple[tuple[str, str], ...], ...],
) -> bool:
    """Check absence only for an unchanged, previously reviewed provider."""
    verified_provider(repo, commit, fingerprints)
    return not any(fnmatch.fnmatchcase(p, glob) for p in source_files(repo, commit))


def request_source(repo: Path, commit: str, request: dict) -> dict:
    """Bounded source operations; audit labels and learned memory are excluded."""
    root = str(repo.resolve())
    path = str(request.get("path", "")).strip("/")
    roots = ("src/agent", "src/nika")
    audit_root = "src/nika/audit"
    if path == audit_root or path.startswith(audit_root + "/"):
        raise SourceUnavailable("audit knowledge is excluded from source evidence")
    root_search = request.get("action") == "search" and path in {"", ".", "src"}
    if request.get("action") == "list" and path in {"", ".", "src"}:
        return {"paths": [p + "/" for p in roots]}
    if not root_search and (
        ".." in Path(path).parts
        or not any(path == p or path.startswith(p + "/") for p in roots)
    ):
        raise SourceUnavailable("use paths under src/agent/ or src/nika/")
    files = [
        p
        for p in source_files(root, commit)
        if (p == path or p.startswith(path + "/"))
        and not p.startswith(audit_root + "/")
    ]
    if request.get("action") == "list":
        return {"paths": files[:80], "total": len(files)}
    if request.get("action") == "read":
        if path not in files:
            raise SourceUnavailable("file absent at the recorded commit")
        lines = read_source(root, commit, path).splitlines()
        start = max(1, int(request.get("start", 1)))
        end = min(len(lines), int(request.get("end", start + 100)), start + 179)
        return {
            "path": path,
            "lines": [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)],
        }
    if request.get("action") != "search" or not str(request.get("query", "")).strip():
        raise SourceUnavailable("request list, read, or a nonempty literal search")
    query = str(request["query"])
    matches = []
    result = _git(
        root,
        "grep",
        "-n",
        "-i",
        "-F",
        "-e",
        query,
        commit,
        "--",
        *(roots if root_search else (path,)),
        allow_no_match=True,
    )
    for hit in result.splitlines():
        parts = hit.split(":", 3)
        if (
            len(parts) == 4
            and parts[2].isdigit()
            and not parts[1].startswith(audit_root + "/")
        ):
            matches.append(
                {"path": parts[1], "line": int(parts[2]), "text": parts[3][:400]}
            )
            if len(matches) == 60:
                break
    return {"matches": matches}


def review_summary(
    path: Path,
    results: list[dict],
    *,
    recorded: int,
    written: list[str],
    calls: list[dict],
    **inventory,
) -> dict:
    """Keep evidence in the per-check file and return only totals to the pipeline."""
    summary = {
        **inventory,
        "recorded": recorded,
        "reviewed": len(results),
        "errors": sum(
            bool(r.get("error") or r.get("curation", {}).get("error")) for r in results
        ),
        "written": sorted(set(written)),
        "model_calls": len(calls),
        "tokens": token_counts(calls),
    }
    path.write_text(json.dumps({**summary, "results": results}, indent=1) + "\n")
    return summary


def planning_config(cfg: ScanConfig, *, max_tokens: int = 3072) -> ScanConfig:
    """Return a deterministic non-thinking scan config for source/fact extraction."""
    return replace(cfg, thinking=False, temperature=0, max_tokens=max_tokens)


def parse_json_reply(reply: dict) -> dict:
    """Require one complete model reply containing one unambiguous JSON object."""
    if not complete_response(reply):
        raise ValueError(reply.get("error") or "incomplete source review")
    data = response_object(reply["content"])
    if data is None:
        raise ValueError("source review needs one unambiguous JSON object")
    return data


def valid_facts(record: dict) -> bool:
    """Replay only source facts backed by the final answer."""
    calls = record.get("calls")
    return bool(
        not record.get("error")
        and isinstance(calls, list)
        and calls
        and complete_response(calls[-1])
        and isinstance(record.get("facts"), dict)
        and response_object(calls[-1]["content"]) == record["facts"]
    )


def acquire_source(
    repo: Path,
    commit: str,
    request: dict,
    observations: list[dict],
    *,
    request_fn: Callable[[Path, str, dict], dict] | None = None,
    only_if_matches: bool = False,
) -> dict:
    """Run one bounded source request and append it to *observations*."""
    result = (request_fn or request_source)(repo, commit, request)
    if not only_if_matches or result.get("matches"):
        observations.append({"source_request": request, "source_result": result})
    return result


def read_observation_paths(
    observations: Iterable[dict], *, require_lines: bool = False
) -> set[str]:
    """Return repository paths successfully read in *observations*."""
    paths: set[str] = set()
    for obs in observations:
        req = obs.get("source_request") or {}
        res = obs.get("source_result") or {}
        if req.get("action") != "read" or res.get("error"):
            continue
        if require_lines and not res.get("lines"):
            continue
        path = res.get("path") or req.get("path")
        if isinstance(path, str) and path:
            paths.add(path)
    return paths


def provider_hashes(
    repo: Path,
    commit: str,
    paths: Iterable[str],
    *,
    hash_fn: Callable[[str, str, str], str] | None = None,
) -> dict[str, str]:
    """Map each repository path to its SHA-256 hash at *commit*."""
    root = str(repo.resolve())
    digest = hash_fn or source_hash
    return {p: digest(root, commit, p) for p in paths}


def _source_action(reply: dict) -> dict:
    """Recover one complete source request from tool tags or explanatory text."""
    try:
        return parse_json_reply(reply)
    except ValueError:
        if reply.get("error") or reply.get("finish") != "stop":
            raise
    decoder = json.JSONDecoder()
    actions = []
    content = reply.get("content") or ""
    for start in re.finditer(r"\{", content):
        try:
            data, _ = decoder.raw_decode(content[start.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("action") in {
            "search",
            "read",
            "list",
            "finish",
        }:
            actions.append(data)
    if len(actions) != 1:
        raise ValueError("source reply must contain one unambiguous JSON action")
    return actions[0]


def read_evidence(
    client: httpx.Client,
    packet: dict,
    commit: str,
    repo: Path,
    cfg: ScanConfig,
    system: str,
    *,
    observations: list | None = None,
    calls: list | None = None,
    max_requests: int = 6,
    chat_fn: Callable[..., dict] | None = None,
    request_fn: Callable[[Path, str, dict], dict] | None = None,
) -> dict:
    """Acquire source witnesses through the same bounded reader for each task."""
    observations = observations if observations is not None else []
    calls = calls if calls is not None else []
    if not 0 <= max_requests <= 6:
        raise ValueError("source request budget must be between zero and six")
    send = chat_fn or chat
    fetch = request_fn or request_source
    format_failed = False
    for turn in range(max_requests + 1):
        data = {**packet, "source_observations": observations}
        if turn == max_requests:
            data["instruction"] = "Source budget exhausted; return finish now."
        reply = send(client, cfg, system, json.dumps(data))
        calls.append(reply)
        try:
            action = _source_action(reply)
        except ValueError:
            if (
                reply.get("error")
                or reply.get("finish") != "stop"
                or turn == max_requests
                or format_failed
            ):
                raise
            format_failed = True
            observations.append(
                {
                    "source_request": {},
                    "source_result": {
                        "error": "Return exactly one JSON action per reply."
                    },
                }
            )
            continue
        allowed = {"search", "read", "list", "finish"}
        if action.get("action") not in allowed:
            nested = [
                action[k]
                for k in ("function", "params", "arguments")
                if isinstance(action.get(k), dict)
                and action[k].get("action") in allowed
            ]
            if len(nested) == 1:
                action = nested[0]
            else:
                observations.append(
                    {
                        "source_request": action,
                        "source_result": {
                            "error": "Return one top-level action: search, read, list, or finish."
                        },
                    }
                )
                continue
        if action.get("action") == "finish":
            return action
        if turn == max_requests:
            raise ValueError("source request budget exhausted")
        try:
            result = fetch(repo, commit, action)
        except (SourceUnavailable, TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        observations.append({"source_request": action, "source_result": result})
    raise ValueError("source reader did not finish")


def find_covering_source_issue(
    kb: KnowledgeBase,
    trial: Trial,
    commit: str,
    repo: Path,
    *,
    kind: Literal["source_absence", "source_text"],
    text: str,
    where: str | None = None,
    step: int | None = None,
) -> tuple[Issue | None, list[dict]]:
    """Return ``(covering_issue, learned_source_reads)`` for one source item."""
    root = str(repo.resolve())
    source_reads: list[dict] = []
    ctx: TrialContext | None = None
    for issue in kb.issues:
        if not in_scope(issue, trial):
            continue
        for sig in issue.detect:
            if sig.kind != kind:
                continue
            if where is not None and where not in sig.where:
                continue
            if not sig.matches_text(text):
                continue
            if step is not None:
                if ctx is None:
                    ctx = TrialContext(trial, kb.policy)
                if not any(h.step == step for h in text_hits(issue, sig, ctx)):
                    continue
            if not source_reads and issue.source_reads:
                source_reads = [row.model_dump() for row in issue.source_reads]
            try:
                if kind == "source_absence":
                    # A present asset also settles this absence check.
                    assert sig.source_glob is not None
                    source_absent(root, commit, sig.source_glob, sig.provider_versions)
                    return issue, source_reads
                if verified_provider(root, commit, sig.provider_versions):
                    return issue, source_reads
            except SourceUnavailable:
                pass
    return None, source_reads


def run_source_audit(
    items: list[dict],
    kb_dir: Path,
    work: Path,
    report_path: Path,
    cfg: ScanConfig | None,
    *,
    item_key: str,
    check_covered: Callable[[KnowledgeBase, dict], tuple[bool, Any]],
    cache_key: Callable[[KnowledgeBase, dict, Any, ScanConfig], str],
    is_valid_cached: Callable[[Any, dict], bool],
    inspect_item: Callable[
        [KnowledgeBase, dict, Any, ScanConfig], tuple[dict, list[dict], bool]
    ],
    curate_item: Callable[[KnowledgeBase, dict, dict], dict],
    precomputed: list[dict] | None = None,
    match_precomputed: bool = True,
    missing_precomputed_error: str = "missing precomputed review",
    curate_missing_precomputed: bool = False,
    initial_kb: KnowledgeBase | None = None,
    extra_summary: Callable[[list[dict]], dict[str, Any]] | None = None,
) -> dict:
    """Run one source-backed audit loop with lazy KB reloads and DictCache persistence."""
    kb = initial_kb
    recorded = 0
    charged: list[dict] = []
    written: list[str] = []
    results: list[dict] = []

    def get_kb() -> KnowledgeBase:
        nonlocal kb
        if kb is None:
            kb = load_kb(kb_dir)
        return kb

    def apply_curation(item: dict, result: dict) -> None:
        nonlocal kb
        curation = curate_item(get_kb(), item, result)
        result["curation"] = curation
        if curation.get("written"):
            written.append(curation["written"])
            kb = None

    if not match_precomputed and (precomputed is not None or cfg is None):
        recorded = sum(bool(check_covered(get_kb(), item)[0]) for item in items)
        results = list(precomputed or [])
        for result in results:
            apply_curation(result.get(item_key, {}), result)
    else:
        cache = DictCache(work)
        for item in items:
            covered, context = check_covered(get_kb(), item)
            if covered:
                recorded += 1
                continue
            if precomputed is not None:
                result = next((r for r in precomputed if r.get(item_key) == item), None)
                if result is None:
                    result = {item_key: item, "error": missing_precomputed_error}
                    if curate_missing_precomputed:
                        apply_curation(item, result)
                    results.append(result)
                    continue
            elif cfg is not None:
                key = cache_key(get_kb(), item, context, cfg)
                cached = cache.get(key)
                if is_valid_cached(cached, item):
                    result = cached
                else:
                    result, item_calls, cacheable = inspect_item(
                        get_kb(), item, context, cfg
                    )
                    charged.extend(item_calls)
                    if cacheable:
                        cache.set(key, result, flush=False)
                    cache.save()
            else:
                continue
            apply_curation(item, result)
            results.append(result)

    inventory = extra_summary(results) if extra_summary is not None else {}
    return review_summary(
        report_path,
        results,
        recorded=recorded,
        written=written,
        calls=charged,
        **inventory,
    )
