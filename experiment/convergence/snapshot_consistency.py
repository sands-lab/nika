"""Compare captured CPU14 snapshots with persistent, qualified KATch evidence.

The model compares IPv4 forwarding projections. Its symbolic hash variable does
not encode a real five-tuple hash, and unmodeled features remain explicit limits.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import itertools
import json
import re
import time
from ipaddress import IPv4Network
from pathlib import Path

import docker

from experiment.convergence.parse import MGMT_NETWORKS, sections
from experiment.convergence.records import completed_record

FRAMEWORK = "4562773ca95eba6580c9870e91cf2ee3357f729c"
MEASUREMENT = "b75f83c0d20f10d37e41dc344498ef31306db4ba"
MODEL_SHA = "e3bb05aed6a54b439da7d876cb2d0336ade6201528632083775ddc388f16b49a"
MODES = ("native", "firecracker", "incus")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def qualify(
    document: dict,
    identities: dict,
    semantics: str,
    sonic_images: set[str] | None = None,
) -> dict:
    """Reject absent forwarding models; retain evidence of projection limits."""
    unsupported, limits, nodes, entries = [], [], {}, []
    owners: dict[str, list[str]] = {}
    for name, node in document["nodes"].items():
        raw = sections(node.get("raw", ""))
        model = node.get("forwarding_model")
        identity = node.get("node_identity") or identities.get(name)
        record = {
            "model": model,
            "identity": identity,
            "image_id": node.get("container_state", {}).get("image_id"),
            "hash_metadata": {
                field: raw.get(field, "not captured")
                for field in (
                    "kernel_release",
                    "ecmp_hash_policy",
                    "ecmp_hash_seed",
                    "ecmp_hash_fields",
                )
            },
        }
        nodes[name] = record
        if identity and identity.get("role") in {"host", "client", "service"}:
            entries.append(name)
        if "error" in node or model not in {"linux", "srlinux", "sonic"}:
            unsupported.append(f"{name}: missing or unsupported model {model!r}")
            continue
        if model == "srlinux":
            if semantics == "hash":
                unsupported.append(f"{name}: vendor hash is not modeled")
            if not raw.get("srlfib"):
                unsupported.append(f"{name}: native SR Linux FIB is missing")
            continue
        parsed = {}
        for field in ("addr", "route4", "rule4", "link_details"):
            try:
                parsed[field] = json.loads(raw[field])
                if not isinstance(parsed[field], list):
                    raise ValueError("expected list")
            except (KeyError, ValueError):
                unsupported.append(f"{name}: absent or invalid {field}")
        for link in parsed.get("addr", []):
            for address in link.get("addr_info", []):
                ip = address.get("local", "")
                if address.get("family") == "inet" and not ip.startswith("127."):
                    if not any(IPv4Network(ip).subnet_of(p) for p in MGMT_NETWORKS):
                        owners.setdefault(ip, []).append(name)
        for rule in parsed.get("rule4", []):
            if rule.get("priority") not in (0, 32766, 32767) or rule.get(
                "table"
            ) not in ("local", "main", "default", 255, 254, 253):
                limits.append(f"{name}: policy routing beyond local/main/default")
        for link in parsed.get("link_details", []):
            kind = link.get("linkinfo", {}).get("info_kind")
            if kind in {"vrf", "bridge", "vxlan", "geneve", "bond"}:
                limits.append(f"{name}: {kind} behavior is not encoded")
        prefixes = {}
        for route in parsed.get("route4", []):
            table = route.get("table", "main")
            if table not in {"main", "local", 254, 255}:
                limits.append(f"{name}: additional routing table {table}")
            if table not in {"main", 254}:
                continue
            if route.get("nhid") and not (
                route.get("gateway") or route.get("via") or route.get("nexthops")
            ):
                unsupported.append(f"{name}: unexpanded nexthop object")
            key = (route.get("dst"), route.get("metric", 0))
            if key in prefixes:
                unsupported.append(f"{name}: duplicate prefix/metric {key}")
            prefixes[key] = True
            if route.get("type") not in (
                None,
                "unicast",
                "blackhole",
                "unreachable",
                "prohibit",
            ):
                limits.append(f"{name}: route type {route.get('type')} is not encoded")
            if route.get("encap") or route.get("tos"):
                limits.append(f"{name}: route encapsulation or TOS is not encoded")
        for table in ("nat4", "filter4", "mangle4"):
            text = raw.get(table)
            if text is None:
                limits.append(f"{name}: {table} rules not established")
            elif re.search(r"(?:^|\n)(?:\[\d+:\d+\] )?-A ", text):
                limits.append(f"{name}: {table} rules require separate semantics")
        nft = raw.get("nft_rules", "")
        if '"rule"' in nft:
            limits.append(f"{name}: nftables rules are not encoded")
        if raw.get("k8s_nodes") or raw.get("k8s_services"):
            limits.append(
                f"{name}: Kubernetes service/pod behavior requires separate semantics"
            )
        if model == "sonic":
            if record["image_id"] not in (sonic_images or set()):
                unsupported.append(
                    f"{name}: no pinned-image kernel forwarding evidence"
                )
            limits.append(
                f"{name}: SONiC kernel forwarding evidence does not establish ASIC or complete packet semantics"
            )
    duplicates = {ip: names for ip, names in owners.items() if len(names) > 1}
    if duplicates:
        unsupported.append(
            "Duplicate nonmanagement address owners require explicit namespace-alias proof"
        )
    if not entries:
        limits.append(
            "No declared business ingress roles; business-entry comparison unavailable"
        )
    limits.extend(
        [
            "IPv4 main/local projection excludes ARP, TTL, filtering and packet rewrites",
            "Unresolved gateways and unknown connected hosts share one modeled external exit",
        ]
    )
    if semantics == "hash":
        limits.append(
            "31-bit ordered weighted hash thresholds; real tuple-to-hash mapping/seed unknown"
        )
    return {
        "status": "unsupported" if unsupported else "partial",
        "projection_eligible": not unsupported,
        "unsupported": sorted(set(unsupported)),
        "limits": sorted(set(limits)),
        "nodes": nodes,
        "node_count": len(nodes),
        "dropped_nodes": [],
        "business_ingress_nodes": sorted(entries),
        "duplicate_owners": duplicates,
    }


def solver(model, definitions: dict, queries: list[str], work: Path) -> list[str]:
    """Keep solver logs and resource receipts even if a query fails or times out."""
    (work / "network.nkpl").write_text(
        "".join(f"{key} = {value}\n" for key, value in definitions.items())
    )
    qdir = work / "queries"
    qdir.mkdir()
    for index, query in enumerate(queries):
        (qdir / f"query-{index:06d}.nkpl").write_text(query + "\n")
    adapter = work / "adapter"
    adapter.mkdir()
    (adapter / "KatchBatch.java").write_bytes(
        (model.ADAPTER / "KatchBatch.java").read_bytes()
    )
    client = docker.from_env()
    container = client.containers.create(
        model.KATCH_IMAGE,
        entrypoint=["/bin/sh", "-c"],
        command=[
            f"javac -J-Xmx256m -cp {model.KATCH_JAR} -d /tmp /adapter/KatchBatch.java"
            f" && exec java -Xmx6g -Xss64m -cp /tmp:{model.KATCH_JAR}"
            " KatchBatch /work/network.nkpl /work/queries"
        ],
        network_disabled=True,
        mem_limit="8g",
        cpuset_cpus="16-19",
        nano_cpus=4_000_000_000,
        environment={"JAVA_TOOL_OPTIONS": "-XX:ActiveProcessorCount=4"},
        labels={"nika.analysis": "snapshot-cpu14-consistency"},
        volumes={
            str(work.resolve()): {"bind": "/work", "mode": "ro"},
            str(adapter.resolve()): {"bind": "/adapter", "mode": "ro"},
        },
    )
    receipt = {"container_id": container.id, "started_epoch": time.time()}
    try:
        container.start()
        receipt["status_code"] = container.wait(timeout=3600)["StatusCode"]
    finally:
        try:
            container.reload()
            receipt.update(
                state=container.attrs.get("State"),
                host_config=container.attrs.get("HostConfig"),
            )
            (work / "batch.log").write_bytes(container.logs())
            write(work / "solver.json", receipt)
        finally:
            container.remove(force=True)
            client.close()
    clean = re.sub(r"\x1b\[[0-9;]*m", "", (work / "batch.log").read_text())
    results = {
        int(number): value
        for value, number in re.findall(
            r"Check (passed|failed) in /work/queries/query-(\d+)\.nkpl", clean
        )
    }
    if receipt["status_code"] != 0 or len(results) != len(queries):
        raise RuntimeError(
            "KATch failed or omitted a query; see retained solver evidence"
        )
    return [results[i] for i in range(len(queries))]


def compare(model, left, right, qualifications: list[dict], work: Path) -> dict:
    names = sorted(left.locations() | right.locations())
    ids = {name: index for index, name in enumerate(names, 1)}
    finals = model.union(
        f"@sw={ids[n]}" for n in names if n.startswith("dlv:") or n == "exit"
    )
    wf = " ⋅ ".join(f"(@d{i}=0 + @d{i}=1)" for i in range(32))
    if left.ecmp == "hash":
        wf += " ⋅ " + " ⋅ ".join(f"(@h{i}=0 + @h{i}=1)" for i in range(31))
    domain = [IPv4Network("0.0.0.0/0")]
    for excluded in (*MGMT_NETWORKS, IPv4Network("127.0.0.0/8")):
        domain = [
            piece
            for prefix in domain
            for piece in (
                prefix.address_exclude(excluded)
                if excluded.subnet_of(prefix)
                else [prefix]
            )
        ]
    domain_test = model.union(model.prefix_test(str(p)) for p in domain)
    entries = sorted(
        set(qualifications[0]["business_ingress_nodes"])
        | set(qualifications[1]["business_ingress_nodes"])
    )
    entry_test = model.union(f"@sw={ids[n]}" for n in entries)
    definitions = {
        "wf": wf,
        "domain": domain_test,
        "ing": entry_test,
        "netA": left.relation(ids),
        "netB": right.relation(ids),
        "fin": finals,
    }
    queries = [
        "check wf ⋅ domain ⋅ netA ≡ wf ⋅ domain ⋅ netB",
        "check wf ⋅ domain ⋅ (netA)⋆ ⋅ fin ≡ wf ⋅ domain ⋅ (netB)⋆ ⋅ fin",
    ]
    if entries:
        queries.append(
            "check wf ⋅ domain ⋅ ing ⋅ (netA)⋆ ⋅ fin ≡ wf ⋅ domain ⋅ ing ⋅ (netB)⋆ ⋅ fin"
        )
    values = solver(model, definitions, queries, work)
    return {
        "one_hop_projection_equivalent": values[0] == "passed",
        "end_to_end_projection_equivalent": values[1] == "passed",
        "business_ingress_projection_equivalent": values[2] == "passed"
        if entries
        else None,
        "business_ingress_nodes": entries,
        "locations": names,
        "ip_domain": [str(p) for p in domain],
        "egress": "Per-node interface delivery plus one collapsed external exit",
    }


def classes(labels: list[str], pairs: dict) -> dict:
    groups = {label: label for label in labels}

    def find(label):
        while groups[label] != label:
            label = groups[label]
        return label

    for (a, b), result in pairs.items():
        if result:
            groups[find(b)] = find(a)
    partitions = {}
    for label in labels:
        partitions.setdefault(find(label), []).append(label)
    return {
        "classes": list(partitions.values()),
        "equivalence_class_count": len(partitions)
        if len(pairs) == len(labels) * (len(labels) - 1) // 2 and labels
        else None,
        "all_captured_pairs_complete": len(pairs)
        == len(labels) * (len(labels) - 1) // 2,
        "complete_pair_denominator": len(pairs),
        "expected_pairs": len(labels) * (len(labels) - 1) // 2,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--model-source", type=Path, required=True)
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--variant", action="append")
    parser.add_argument("--sonic-evidence", type=Path)
    args = parser.parse_args()
    assert sha(args.model_source) == MODEL_SHA, "Model source must be frozen"
    provenance = json.loads((args.root / "source-provenance.json").read_text())
    assert provenance["framework_commit"] == FRAMEWORK
    assert provenance["measurement_commit"] == MEASUREMENT
    manifest = json.loads((args.root / "manifest.json").read_text())
    args.out.mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location(
        "snapshot_frozen_model", args.model_source
    )
    model = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(model)
    model.ADAPTER = args.adapter
    encoding_sha = hashlib.sha256(
        (
            MODEL_SHA
            + model.KATCH_IMAGE
            + model.KATCH_JAR
            + "".join(
                inspect.getsource(fn).strip() for fn in (qualify, solver, compare)
            )
        ).encode()
        + (model.ADAPTER / "KatchBatch.java").read_bytes()
    ).hexdigest()
    sonic_evidence = (
        json.loads(args.sonic_evidence.read_text()) if args.sonic_evidence else {}
    )
    sonic_images = set(sonic_evidence.get("qualified_kernel_images", []))
    summary = {
        "framework_commit": FRAMEWORK,
        "measurement_commit": MEASUREMENT,
        "model_sha256": MODEL_SHA,
        "analysis_driver_sha256": sha(Path(__file__)),
        "encoding_sha256": encoding_sha,
        "solver_image": model.KATCH_IMAGE,
        "solver_jar": model.KATCH_JAR,
        "sonic_evidence_sha256": sha(args.sonic_evidence)
        if args.sonic_evidence
        else None,
        "scope": "IPv4 forwarding projection, not full physical dataplane equivalence",
        "hash_scope": "Symbolic ordered weighted thresholds, not actual five-tuple equivalence",
        "expected_variants": len(manifest["variants"]),
        "variants": {},
    }
    for variant in manifest["variants"]:
        vid = variant["id"]
        if args.variant and vid not in args.variant:
            continue
        target = args.out / vid
        target.mkdir(exist_ok=True)
        exports = {}
        for mode in MODES:
            for run in sorted((args.root / "internal" / vid / mode).glob("run_*")):
                record = completed_record(run)
                if record is None:
                    continue
                meta = json.loads(record.read_text())
                observed = dict(meta.get("deployment_params", {}))
                if (
                    "topo_size" not in variant["params"]
                    and observed.get("topo_size") is None
                ):
                    observed.pop("topo_size", None)
                if observed != variant["params"]:
                    raise ValueError(f"Deployment mismatch: {run}")
                canonical = next((run / "session").glob("*/run.json"), None)
                identities = (
                    json.loads(canonical.read_text())
                    .get("metadata", {})
                    .get("machine_identities", {})
                    if canonical
                    else {}
                )
                for delay in (0, 60):
                    p = run / f"dump_{delay}.json"
                    if p.exists():
                        exports[f"{mode}-{run.name}-t{delay}"] = (
                            p,
                            json.loads(p.read_text()),
                            identities,
                        )
        result = {
            "params": variant["params"],
            "captured_exports": len(exports),
            "expected_exports": 18,
            "semantics": {},
        }
        for semantics in ("set", "hash"):
            folder = target / semantics
            folder.mkdir(exist_ok=True)
            eligibility = {
                label: qualify(doc, identities, semantics, sonic_images)
                for label, (_p, doc, identities) in exports.items()
            }
            for label, (_path, document, _identities) in exports.items():
                if "namespace_alias_projection" in document:
                    eligibility[label]["namespace_alias_projection"] = document[
                        "namespace_alias_projection"
                    ]
            write(folder / "qualification.json", eligibility)
            planes = {}
            for label, (_p, doc, _ids) in exports.items():
                if eligibility[label]["projection_eligible"]:
                    try:
                        planes[label] = model.Plane(doc, set(), semantics)
                    except Exception as exc:
                        eligibility[label].update(
                            projection_eligible=False,
                            status="unsupported",
                            model_error=repr(exc),
                        )
            write(folder / "qualification.json", eligibility)
            comparisons = {}
            for a, b in itertools.combinations(sorted(planes), 2):
                same_time = a.rsplit("-t", 1)[1] == b.rsplit("-t", 1)[1]
                same_run = a.rsplit("-t", 1)[0] == b.rsplit("-t", 1)[0]
                if not same_time and not same_run:
                    continue
                pair = folder / f"{a}__{b}"
                inputs = {label: sha(exports[label][0]) for label in (a, b)}
                receipt = pair / "receipt.json"
                if receipt.exists():
                    record = json.loads(receipt.read_text())
                    assert (
                        record["inputs"] == inputs
                        and record["encoding_sha256"] == encoding_sha
                    )
                else:
                    pair.mkdir(exist_ok=True)
                    if any(pair.iterdir()):
                        raise RuntimeError(
                            f"Incomplete retained attempt needs a new attempt directory: {pair}"
                        )
                    record = {
                        "inputs": inputs,
                        "driver_sha256": summary["analysis_driver_sha256"],
                        "encoding_sha256": encoding_sha,
                        "started_epoch": time.time(),
                        "status": "running",
                    }
                    write(receipt, record)
                    try:
                        record.update(
                            compare(
                                model,
                                planes[a],
                                planes[b],
                                [eligibility[a], eligibility[b]],
                                pair,
                            ),
                            status="complete",
                        )
                    except Exception as exc:
                        record.update(status="failed", error=repr(exc))
                    record["finished_epoch"] = time.time()
                    write(receipt, record)
                comparisons[f"{a}__{b}"] = record
            partitions = {}
            for delay in (0, 60):
                for mode in (*MODES, "all_methods"):
                    labels = [
                        label
                        for label in planes
                        if label.endswith(f"-t{delay}")
                        and (mode == "all_methods" or label.startswith(mode + "-"))
                    ]
                    complete = {
                        (a, b): rec["one_hop_projection_equivalent"]
                        for key, rec in comparisons.items()
                        for a, b in [key.split("__")]
                        if a in labels and b in labels and rec["status"] == "complete"
                    }
                    partitions[f"{mode}-t{delay}"] = classes(labels, complete)
                    partition = partitions[f"{mode}-t{delay}"]
                    partition["captured_eligible_samples"] = len(labels)
                    partition["expected_samples"] = 9 if mode == "all_methods" else 3
                    partition["formal_complete"] = (
                        len(labels) == partition["expected_samples"]
                        and partition["all_captured_pairs_complete"]
                    )
                    if not partition["formal_complete"]:
                        partition["equivalence_class_count"] = None
            result["semantics"][semantics] = {
                "eligible_exports": len(planes),
                "expected_exports": 18,
                "qualification": str(folder / "qualification.json"),
                "comparisons": {
                    k: {
                        "status": v["status"],
                        "one_hop_projection_equivalent": v.get(
                            "one_hop_projection_equivalent"
                        ),
                        "end_to_end_projection_equivalent": v.get(
                            "end_to_end_projection_equivalent"
                        ),
                    }
                    for k, v in comparisons.items()
                },
                "partitions": partitions,
            }
        summary["variants"][vid] = result
        write(target / "summary.json", result)
        write(args.out / "summary.json", summary)
    summary["updated_epoch"] = time.time()
    write(args.out / "summary.json", summary)


if __name__ == "__main__":
    main()
