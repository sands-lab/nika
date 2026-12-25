"""Candidate selection, incremental mode resolution, and shard planning for CI."""

from __future__ import annotations

import argparse
import json
import math
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Size-l failures whose load generators or timing races exceed 4-vCPU hosted VMs.
HEAVY_LARGE_FAILURES = frozenset(
    {
        "load_balancer_overload",
        "sender_resource_contention",
        "receiver_resource_contention",
        "lb_pending_connection_update_race",
        "web_dos_attack",
    }
)

HOSTED_POOLS = ("hosted-light", "hosted-large", "hosted-k8s", "hosted-clab")
HEAVY_POOLS = ("heavy-large", "heavy-clab")
EXECUTION_POOLS = (*HOSTED_POOLS, *HEAVY_POOLS)

# Target maximum hosted shards per pool, balanced by estimated case weight.
POOL_SHARD_SPECS: dict[str, tuple[int, int]] = {
    # pool -> (target_cases_per_shard, max_shards)
    "hosted-light": (8, 12),
    "hosted-large": (5, 9),
    "hosted-k8s": (3, 7),
    "hosted-clab": (3, 2),
    "heavy-large": (12, 2),
    "heavy-clab": (12, 2),
}

_SHARED_FALLBACK_PREFIXES = (
    "scripts/release_admission/",
    ".github/workflows/release-admission.yml",
    "src/nika/",
    "scripts/install.sh",
    "pyproject.toml",
    "uv.lock",
)
_CANDIDATE_DIR_RE = re.compile(
    r"^benchmark/(releases|candidates)/[a-zA-Z0-9][a-zA-Z0-9._-]*$"
)


def _pinned_engine_tag(directory: Path) -> str:
    manifest = directory / "RELEASE.yaml"
    if not manifest.is_file():
        return ""
    text = manifest.read_text(encoding="utf-8")
    try:
        import yaml
    except ImportError:
        in_engine = False
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            if not line[0].isspace():
                in_engine = line.strip() == "engine:"
                continue
            if in_engine:
                stripped = line.strip()
                for key in ("tag:", "image:"):
                    if stripped.startswith(key):
                        val = stripped[len(key) :].strip().strip("'\"")
                        return val or "declared"
        return "declared" if re.search(r"(?m)^engine:\s*\S+", text) else ""
    data = yaml.safe_load(text)
    engine = (data or {}).get("engine") if isinstance(data, dict) else None
    if isinstance(engine, dict):
        return str(engine.get("tag") or engine.get("image") or "declared")
    return ""


def detect_candidate(
    *,
    event: str,
    repo: Path,
    dispatch_dir: str = "",
    ref_name: str = "",
    changed_files: list[str] | None = None,
) -> tuple[str | None, list[str]]:
    """Return ``(candidate_rel_dir_or_None, skip_notices)``.

    Returns ``None`` when admission should skip cleanly (for example, a PR that
    touches only a pinned ``benchmark/releases/*/RELEASE.yaml`` or touches no
    candidate directory). Raises ``ValueError`` if a candidate specification is
    invalid or a single run touches multiple unpinned candidates.
    """
    notices: list[str] = []
    if event == "workflow_dispatch":
        raw_dirs = [dispatch_dir.strip()] if dispatch_dir.strip() else []
    elif event == "pull_request":
        dirs_set: set[str] = set()
        for path in changed_files or []:
            parts = path.strip().split("/")
            if (
                len(parts) >= 3
                and parts[0] == "benchmark"
                and parts[1]
                in {
                    "releases",
                    "candidates",
                }
            ):
                candidate_path = "/".join(parts[:3])
                if (repo / candidate_path).is_dir():
                    dirs_set.add(candidate_path)
        raw_dirs = sorted(dirs_set)
    else:
        version = ref_name.removeprefix("benchmark-")
        raw_dirs = [f"benchmark/releases/{version}"]

    if event != "pull_request" and not raw_dirs:
        raise ValueError("No candidate directory specified for release admission")

    candidates: list[str] = []
    for rel in raw_dirs:
        if not _CANDIDATE_DIR_RE.fullmatch(rel):
            raise ValueError(f"Invalid candidate directory path: {rel!r}")
        full = repo / rel
        if rel.startswith("benchmark/releases/"):
            engine = _pinned_engine_tag(full)
            if engine:
                notices.append(
                    f"{rel} pins benchmark engine {engine}, so admission does not apply. "
                    "Verify the release on its engine with release-engine-verify.yml."
                )
                continue
        if not (full / "dev.yaml").is_file() or not (full / "test.yaml").is_file():
            if event == "pull_request":
                continue
            raise ValueError(f"Candidate {rel} is missing dev.yaml or test.yaml")
        candidates.append(rel)

    if not candidates:
        return None, notices
    if len(candidates) > 1:
        raise ValueError(
            f"Release admission accepts one candidate per run, found: {candidates}"
        )
    return candidates[0], notices


def _read_yaml_rows_at_rev(repo: Path, rel_path: str, rev: str | None) -> list[dict]:
    """Load split rows from ``rev`` (or working tree when ``rev`` is None)."""
    if rev is None:
        target = repo / rel_path
        text = target.read_text(encoding="utf-8") if target.is_file() else ""
    else:
        shown = subprocess.run(
            ["git", "show", f"{rev}:{rel_path}"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        text = shown.stdout if shown.returncode == 0 else ""
    if not text:
        return []
    import yaml

    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return []
    if "cases" not in data:
        return [data] if isinstance(data.get("scenario"), str) else []
    rows: list[dict] = []
    for entry in data.get("cases") or []:
        if isinstance(entry, dict):
            rows.append(dict(entry))
        elif isinstance(entry, str):
            child = posixpath.normpath(
                posixpath.join(posixpath.dirname(rel_path), entry)
            )
            rows.extend(_read_yaml_rows_at_rev(repo, child, rev))
    for row in rows:
        if "problem" in row and "failure" not in row:
            row["failure"] = row.pop("problem")
        if "problems" in row and "failures" not in row:
            row["failures"] = row.pop("problems")
    return rows


def resolve_admission_mode(
    *,
    event: str,
    requested_mode: str,
    has_freeze_label: bool,
    changed_files: list[str],
) -> tuple[str, str]:
    """Return ``(effective_mode, reason)`` where ``effective_mode`` is ``full`` or ``incremental``."""
    if event == "push":
        return "full", "tag push requires full admission"
    if event == "pull_request":
        if has_freeze_label:
            return "full", "PR carries freeze-admission label"
        mode = "incremental"
    else:
        mode = requested_mode if requested_mode in {"full", "incremental"} else "full"
    if mode == "full":
        return "full", "explicit full admission requested"
    shared_touched = [
        path for path in changed_files if path.startswith(_SHARED_FALLBACK_PREFIXES)
    ]
    if shared_touched:
        return (
            "full",
            f"shared runtime or admission files changed ({shared_touched[0]})",
        )
    return "incremental", "incremental candidate diff"


def select_incremental_rows(
    all_rows: list[dict[str, Any]],
    *,
    candidate_rel: str,
    base_rev: str | None,
    repo: Path,
) -> list[dict[str, Any]]:
    """Return changed or added candidate rows vs ``base_rev`` plus their confusable cluster."""
    from nika.release.admission_receipt import case_id
    from scripts.release_admission.environment import identity_from_row
    from scripts.release_admission.matrix import _copy_row, share_neighbors

    if not base_rev:
        return list(all_rows)
    base_keys: set[str] = set()
    for split_name in ("dev.yaml", "test.yaml"):
        for raw in _read_yaml_rows_at_rev(
            repo, f"{candidate_rel}/{split_name}", base_rev
        ):
            try:
                base_keys.add(identity_from_row(_copy_row(raw)).key())
            except Exception:  # noqa: BLE001 - unparseable historical rows force re-admit
                continue

    working = [_copy_row(row) for row in all_rows]
    share_neighbors(working)
    by_key = {identity_from_row(row).key(): row for row in working}
    changed_keys = [key for key in by_key if key not in base_keys]
    if not changed_keys:
        return []

    # Expand across symmetric _shared / _reverse confusable edges.
    included: set[str] = set()
    stack = list(changed_keys)
    while stack:
        key = stack.pop()
        if key in included or key not in by_key:
            continue
        included.add(key)
        row = by_key[key]
        for source in row.get("_reverse", ()):
            peer_key = identity_from_row(source).key()
            if peer_key not in included:
                stack.append(peer_key)
        for neighbor_keys in row.get("_shared", {}).values():
            for peer_key in neighbor_keys:
                if peer_key not in included:
                    stack.append(peer_key)

    selected_ids = {case_id(by_key[key]) for key in included}
    return [row for row in all_rows if case_id(row) in selected_ids]


def estimated_row_cost(row: dict[str, Any]) -> float:
    """Deterministic relative runtime weight for balanced shard packing."""
    from nika.incident import is_healthy_case
    from scripts.release_admission.confusable import neighbors

    fault = str(row.get("failure") or "")
    scenario = str(row.get("scenario") or "")
    if is_healthy_case(fault):
        return 0.7
    weight = 1.0
    if scenario == "llmd_lab":
        weight = 1.25
    elif scenario in {
        "sdn_l3_clos",
        "p4_dc_gateway",
        "p4_dc_fabric",
    } or scenario.startswith("isp_"):
        weight = 1.35
    elif scenario in {"campus_lan", "enterprise_branch"}:
        weight = 1.15
    shared = set((row.get("_shared") or {}).keys())
    unshared_neighbors = len(set(neighbors(fault)) - shared)
    if unshared_neighbors:
        weight += 0.35 * min(unshared_neighbors, 2)
    return round(weight, 3)


def connected_neighbor_groups(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Partition ``rows`` (after ``share_neighbors``) into connected components."""
    from scripts.release_admission.environment import identity_from_row

    remaining = {identity_from_row(row).key(): row for row in rows}
    groups: list[list[dict[str, Any]]] = []
    while remaining:
        pending = [next(iter(remaining))]
        group: list[dict[str, Any]] = []
        while pending:
            row = remaining.pop(pending.pop(), None)
            if row is None:
                continue
            group.append(row)
            pending.extend(
                identity_from_row(source).key() for source in row.get("_reverse", ())
            )
            for keys in (row.get("_shared") or {}).values():
                pending.extend(keys)
        groups.append(group)
    return groups


def balance_shards(
    rows: list[dict[str, Any]], count: int
) -> list[list[dict[str, Any]]]:
    """Pack connected neighbor groups into ``count`` cost-balanced shards."""
    from nika.release.admission_receipt import case_id

    if count <= 1:
        return [list(rows)] if rows else [[]]
    groups = connected_neighbor_groups(rows)
    scored = [
        (
            sum(estimated_row_cost(row) for row in group),
            len(group),
            min(case_id(row) for row in group),
            sorted(group, key=case_id),
        )
        for group in groups
    ]
    shards: list[list[dict[str, Any]]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for cost, _size, _tie, group in sorted(
        scored, key=lambda item: (-item[0], -item[1], item[2])
    ):
        target_idx = min(
            range(count), key=lambda idx: (totals[idx], len(shards[idx]), idx)
        )
        shards[target_idx].extend(group)
        totals[target_idx] = round(totals[target_idx] + cost, 4)
    return shards


def assign_execution_pools(
    rows: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Route candidate rows into hosted and heavy execution pools.

    Connected confusable-neighbor components stay in the same pool so shared
    negative-control observations never cross runner pools.
    """
    from nika.incident import row_failures
    from nika.release.admission_receipt import case_id
    from scripts.release_admission.matrix import (
        _copy_row,
        effective_class,
        share_neighbors,
    )

    by_class: dict[str, list[dict[str, Any]]] = {
        "light": [],
        "large": [],
        "k8s": [],
        "clab": [],
    }
    for row in sorted(rows, key=case_id):
        copied = _copy_row(row)
        by_class[effective_class(copied)].append(copied)

    pools: dict[str, list[dict[str, Any]]] = {name: [] for name in EXECUTION_POOLS}
    if by_class["light"]:
        share_neighbors(by_class["light"])
        pools["hosted-light"] = by_class["light"]
    if by_class["k8s"]:
        share_neighbors(by_class["k8s"])
        pools["hosted-k8s"] = by_class["k8s"]
    if by_class["clab"]:
        min3 = [r for r in by_class["clab"] if r["scenario"] == "min3clos"]
        srl_isp = [r for r in by_class["clab"] if r["scenario"] != "min3clos"]
        if min3:
            share_neighbors(min3)
            pools["hosted-clab"] = min3
        if srl_isp:
            share_neighbors(srl_isp)
            pools["heavy-clab"] = srl_isp
    if by_class["large"]:
        share_neighbors(by_class["large"])
        for group in connected_neighbor_groups(by_class["large"]):
            if any(
                member in HEAVY_LARGE_FAILURES
                for row in group
                for member in row_failures(row)
            ):
                pools["heavy-large"].extend(sorted(group, key=case_id))
            else:
                pools["hosted-large"].extend(sorted(group, key=case_id))
        # Re-normalize _shared/_reverse within each split large pool.
        for name in ("hosted-large", "heavy-large"):
            if pools[name]:
                share_neighbors(pools[name])
    return pools


def build_workflow_plan(
    *,
    candidate_rel: str,
    repo: Path,
    event: str,
    requested_mode: str = "full",
    has_freeze_label: bool = False,
    base_rev: str | None = None,
    changed_files: list[str] | None = None,
    static_shards: int = 4,
) -> dict[str, Any]:
    """Compute GitHub Actions outputs for ``release-admission.yml``."""
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
    from nika.release import collect_images_for_cases
    from nika.release.admission_receipt import case_id
    from scripts.release_admission.matrix import admission_plan
    from scripts.release_admission.static_gate import shard_rows as static_shard_rows

    candidate_dir = repo / candidate_rel
    all_rows = sorted(
        admission_plan(
            cases_file=[candidate_dir / "dev.yaml", candidate_dir / "test.yaml"]
        ),
        key=case_id,
    )
    mode, mode_reason = resolve_admission_mode(
        event=event,
        requested_mode=requested_mode,
        has_freeze_label=has_freeze_label,
        changed_files=changed_files or [],
    )
    if mode == "incremental":
        live_rows = select_incremental_rows(
            all_rows,
            candidate_rel=candidate_rel,
            base_rev=base_rev,
            repo=repo,
        )
    else:
        live_rows = list(all_rows)

    non_empty_static = [s for s in static_shard_rows(all_rows, static_shards) if s]
    static_count = max(1, len(non_empty_static))

    pools = (
        assign_execution_pools(live_rows)
        if live_rows
        else {p: [] for p in EXECUTION_POOLS}
    )
    hosted_matrix: list[dict[str, Any]] = []
    heavy_matrix: list[dict[str, Any]] = []

    for pool_name in EXECUTION_POOLS:
        pool_items = pools[pool_name]
        if not pool_items:
            continue
        target_per_shard, max_shards = POOL_SHARD_SPECS[pool_name]
        desired = min(max(1, math.ceil(len(pool_items) / target_per_shard)), max_shards)
        shards = [s for s in balance_shards(pool_items, desired) if s]
        count = len(shards)
        pool_images = collect_images_for_cases(pool_items)
        upstream = [img for img in pool_images if not img.startswith("nika/")]
        for idx in range(count):
            short = pool_name.removeprefix("hosted-").removeprefix("heavy-")
            label = f"{short} shard {idx}" if count > 1 else short
            entry = {
                "label": label,
                "pool": pool_name,
                "shard_index": idx,
                "shard_count": count,
                "jobs": 1,
                "needs_clab": pool_name.endswith("-clab"),
                "upstream_images": " ".join(upstream),
            }
            if pool_name in HOSTED_POOLS:
                hosted_matrix.append(entry)
            else:
                heavy_matrix.append(entry)

    from nika.failures.registry import get_failure_class
    from nika.incident import is_healthy_case, row_failures
    from scripts.release_admission.confusable import neighbors

    all_required_images = collect_images_for_cases(all_rows)
    live_images = collect_images_for_cases(live_rows) if live_rows else []
    local_image_set: set[str] = {
        img for img in [*all_required_images, *live_images] if img.startswith("nika/")
    }
    for row in live_rows:
        for member in row_failures(row):
            if is_healthy_case(member):
                continue
            for lookalike in neighbors(member):
                cls = get_failure_class(lookalike)
                if cls is not None:
                    local_image_set.update(
                        img
                        for img in getattr(cls, "REQUIRED_HOST_IMAGES", ())
                        if img.startswith("nika/")
                    )
    if any(img.startswith("nika/") for img in all_required_images):
        local_image_set.add(nika_image("p4"))
    local_images = sorted(local_image_set)

    has_hosted = bool(hosted_matrix)
    has_heavy = bool(heavy_matrix)
    placeholder = [
        {
            "label": "none",
            "pool": "none",
            "shard_index": 0,
            "shard_count": 1,
            "jobs": 1,
            "needs_clab": False,
            "upstream_images": "",
        }
    ]
    return {
        "skip": "false",
        "candidate": candidate_rel,
        "mode": mode,
        "mode_reason": mode_reason,
        "total_cases": str(len(all_rows)),
        "live_cases": str(len(live_rows)),
        "case_ids": (
            json.dumps([case_id(row) for row in live_rows])
            if mode == "incremental"
            else ""
        ),
        "static_shards": json.dumps(list(range(static_count))),
        "static_shard_count": str(static_count),
        "has_local_images": "true"
        if (local_images and (has_hosted or has_heavy or mode == "full"))
        else "false",
        "local_images": " ".join(local_images),
        "has_hosted": "true" if has_hosted else "false",
        "hosted_matrix": json.dumps(hosted_matrix if has_hosted else placeholder),
        "has_heavy": "true" if has_heavy else "false",
        "heavy_matrix": json.dumps(heavy_matrix if has_heavy else placeholder),
    }


def empty_skip_outputs() -> dict[str, str]:
    placeholder = json.dumps(
        [
            {
                "label": "none",
                "pool": "none",
                "shard_index": 0,
                "shard_count": 1,
                "jobs": 1,
                "needs_clab": False,
                "upstream_images": "",
            }
        ]
    )
    return {
        "skip": "true",
        "candidate": "",
        "mode": "skip",
        "mode_reason": "no unpinned candidate touched",
        "total_cases": "0",
        "live_cases": "0",
        "case_ids": "",
        "static_shards": "[0]",
        "static_shard_count": "1",
        "has_local_images": "false",
        "local_images": "",
        "has_hosted": "false",
        "hosted_matrix": placeholder,
        "has_heavy": "false",
        "heavy_matrix": placeholder,
    }


def _emit(outputs: dict[str, str]) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    text = "".join(f"{key}={value}\n" for key, value in outputs.items())
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("detect", "plan"))
    parser.add_argument("--event", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--dispatch-dir", default="")
    parser.add_argument("--ref-name", default="")
    parser.add_argument("--base", default="")
    parser.add_argument("--mode", default="full")
    parser.add_argument("--freeze-label", action="store_true")
    parser.add_argument("--changed-files", type=Path)
    parser.add_argument("--candidate", default="")
    args = parser.parse_args(argv)

    changed: list[str] = []
    if args.changed_files and args.changed_files.is_file():
        changed = [
            line.strip()
            for line in args.changed_files.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    if args.step == "detect":
        candidate, notices = detect_candidate(
            event=args.event,
            repo=args.repo,
            dispatch_dir=args.dispatch_dir,
            ref_name=args.ref_name,
            changed_files=changed,
        )
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        for message in notices:
            print(f"::notice title=Release admission skipped::{message}")
            if summary_path:
                with open(summary_path, "a", encoding="utf-8") as handle:
                    handle.write(f"{message}\n")
        if candidate is None:
            _emit(empty_skip_outputs())
        else:
            _emit({"detect_skip": "false", "detected_candidate": candidate})
        return 0

    if not args.candidate:
        raise ValueError("--candidate is required for plan step")
    outputs = build_workflow_plan(
        candidate_rel=args.candidate,
        repo=args.repo,
        event=args.event,
        requested_mode=args.mode,
        has_freeze_label=args.freeze_label,
        base_rev=args.base or None,
        changed_files=changed,
    )
    _emit(outputs)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(
                f"### Release admission plan (`{args.candidate}`)\n\n"
                f"- Mode: `{outputs['mode']}` ({outputs['mode_reason']})\n"
                f"- Total candidate cases: `{outputs['total_cases']}`\n"
                f"- Live cases selected: `{outputs['live_cases']}`\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
