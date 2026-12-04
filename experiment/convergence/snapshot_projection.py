"""Prepare forwarding projections from captured, declared shared namespaces.

Raw observations stay unchanged. An observer that explicitly joins another
container's namespace is merged only when its captured forwarding view matches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from experiment.convergence.parse import sections
from experiment.convergence.records import completed_record


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def link(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and os.path.samefile(source, target):
        return
    temporary = target.with_name(target.name + ".tmp")
    temporary.unlink(missing_ok=True)
    os.link(source, temporary)
    temporary.replace(target)


def declaration(run: Path, mode: str, meta: dict) -> tuple[dict, dict]:
    log = (
        run.parents[1] / f"{mode}-phases.jsonl"
        if mode == "native"
        else run / "tool_windows_0.guest-phases.jsonl"
    )
    if not log.exists():
        return {}, {}
    events = []
    for line in log.read_text().splitlines():
        event = json.loads(line)
        if event.get("phase") != "containerlab_resource_policy_before_deploy":
            continue
        if mode == "native" and not (
            meta["started_at"]
            <= event.get("epoch", 0)
            <= meta["started_at"] + meta["timings"]["deploy_sec"] + 30
        ):
            continue
        events.append(event)
    if not events:
        return {}, {}
    event = events[-1]
    nodes = event["topology"]["topology"]["nodes"]
    aliases = {
        name: value["network-mode"].removeprefix("container:")
        for name, value in nodes.items()
        if str(value.get("network-mode", "")).startswith("container:")
    }
    evidence = {
        "source_file": str(log),
        "event_sha256": hashlib.sha256(
            json.dumps(event, sort_keys=True).encode()
        ).hexdigest(),
        "topology_sha256": event.get("topology_sha256"),
        "contract": "Consumed topology declares network-mode: container:<owner>",
    }
    return aliases, evidence


def addresses(raw: dict) -> list:
    # iproute2 versions add address-protocol display fields. Compare the actual
    # interface/address ownership used by the IPv4 and link-local gateway model.
    return sorted(
        (
            entry["ifname"],
            address.get("family"),
            address.get("local"),
            address.get("prefixlen"),
            address.get("scope"),
        )
        for entry in json.loads(raw["addr"])
        for address in entry.get("addr_info", [])
    )


def project(
    document: dict, aliases: dict, evidence: dict, raw_sha: str
) -> tuple[dict, dict]:
    nodes = document["nodes"]
    merged, failures = {}, {}
    for alias, owner in aliases.items():
        if alias not in nodes:
            continue
        seen = {alias}
        while owner in aliases and owner not in seen:
            seen.add(owner)
            owner = aliases[owner]
        if owner in seen or owner not in nodes:
            failures[alias] = "Declared owner is absent or cyclic"
            continue
        a, b = nodes[alias], nodes[owner]
        identity = a.get("node_identity") or {}
        if identity.get("role") in {"host", "client", "service"}:
            failures[alias] = "Business-entry alias roles require a separate mapping"
            continue
        if a.get("forwarding_model") != "linux" or b.get("forwarding_model") not in {
            "linux",
            "sonic",
        }:
            failures[alias] = (
                "Namespace views do not use the same kernel forwarding model"
            )
            continue
        try:
            left, right = sections(a["raw"]), sections(b["raw"])
            equal = addresses(left) == addresses(right) and all(
                json.loads(left[key]) == json.loads(right[key])
                for key in ("route4", "rule4")
            )
        except (KeyError, ValueError, TypeError) as exc:
            failures[alias] = f"Forwarding evidence unavailable: {exc}"
            continue
        if not equal:
            failures[alias] = "Captured address, IPv4 FIB or policy-rule views differ"
            continue
        merged[alias] = owner
    report = {
        "raw_dump_sha256": raw_sha,
        "logical_observations": len(nodes),
        "aliases": merged,
        "unresolved_aliases": failures,
        "declaration": evidence,
        "equality_basis": "Matching interface/address ownership, full captured IPv4 route objects and policy rules; no new samples",
    }
    if not merged:
        return document, report
    result = dict(document)
    result["nodes"] = {
        name: value for name, value in nodes.items() if name not in merged
    }
    report["canonical_namespace_count"] = len(result["nodes"])
    result["namespace_alias_projection"] = report
    return result, report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    link(args.root / "manifest.json", args.out / "manifest.json")
    provenance = json.loads((args.root / "source-provenance.json").read_text())
    provenance["forwarding_projection"] = {
        "raw_root": str(args.root),
        "transform_sha256": digest(Path(__file__)),
        "scope": "Declared observer namespace aliases with matching captured forwarding views only; independent forwarding nodes retained",
    }
    (args.out / "source-provenance.json").write_text(
        json.dumps(provenance, indent=2) + "\n"
    )
    counts = {
        "completed_runs": 0,
        "captures": 0,
        "merged_alias_observations": 0,
        "unresolved_alias_observations": 0,
    }
    for run in sorted((args.root / "internal").glob("*/*/run_*")):
        meta_path = completed_record(run)
        if meta_path is None:
            continue
        meta = json.loads(meta_path.read_text())
        mode = meta["mode"]
        target = args.out / run.relative_to(args.root)
        target.mkdir(parents=True, exist_ok=True)
        link(meta_path, target / meta_path.name)
        acceptance = run / "timing-resource-acceptance.json"
        if acceptance.exists():
            link(acceptance, target / acceptance.name)
        for session_meta in (run / "session").glob("*/run.json"):
            link(session_meta, args.out / session_meta.relative_to(args.root))
        aliases, evidence = declaration(run, mode, meta)
        for delay in (0, 60):
            source = run / f"dump_{delay}.json"
            if not source.exists():
                continue
            document = json.loads(source.read_text())
            projected, report = project(document, aliases, evidence, digest(source))
            output = target / source.name
            if report["aliases"]:
                # Replace a possible hardlink without changing any raw file.
                temporary = output.with_name(output.name + ".tmp")
                temporary.write_text(json.dumps(projected, sort_keys=True) + "\n")
                temporary.replace(output)
            else:
                link(source, output)
            (target / f"namespace-aliases_{delay}.json").write_text(
                json.dumps(report, indent=2) + "\n"
            )
            counts["captures"] += 1
            counts["merged_alias_observations"] += len(report["aliases"])
            counts["unresolved_alias_observations"] += len(report["unresolved_aliases"])
        counts["completed_runs"] += 1
    (args.out / "projection-status.json").write_text(
        json.dumps(counts, indent=2) + "\n"
    )
    print(json.dumps(counts), flush=True)


if __name__ == "__main__":
    main()
