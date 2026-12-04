"""Calculate convergence metrics from the original specifications and receipts."""

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher

from .validator import ping_contract


def live_pass(result):
    return all(result.get(key) == "passed" for key in ("L1", "L2", "L3"))


def scopes(spec):
    yield "healthy", spec.healthy
    if spec.runtime_requirements:
        yield "healthy-additional", spec.runtime_requirements
    for incident in spec.incidents:
        yield incident.name, incident.requirements
        yield f"{incident.name}-recovered", spec.healthy
        if incident.runtime_requirements:
            yield f"{incident.name}-additional", incident.runtime_requirements
        if spec.runtime_requirements:
            yield f"{incident.name}-recovered-additional", spec.runtime_requirements


def rows(path):
    return json.loads(path.read_text())["results"] if path.is_file() else []


def observations(directory, spec):
    for state, contract in scopes(spec):
        observed = {
            row["intent"]: row for row in rows(directory / f"runtime-{state}.json")
        }
        for intent in contract.intents:
            yield state, intent, observed.get(intent.id, {"status": "not_run"})


def counts(statuses):
    ok = sum(status == "passed" for status in statuses)
    return {
        "passed": ok,
        "total": len(statuses),
        "pct": 100 * ok / len(statuses) if statuses else None,
    }


def changes(before, after):
    if before is None:
        return {
            "changed_devices": [],
            "changed_device_count": 0,
            "diff_lines_added": 0,
            "diff_lines_removed": 0,
        }
    changed = sorted(
        node
        for node in before.keys() | after.keys()
        if before.get(node) != after.get(node)
    )
    added = removed = 0
    for node in changed:
        old, new = before.get(node, "").splitlines(), after.get(node, "").splitlines()
        for op, old_start, old_end, new_start, new_end in SequenceMatcher(
            None, old, new, autojunk=False
        ).get_opcodes():
            if op != "equal":
                added += new_end - new_start
                removed += old_end - old_start
    return {
        "changed_devices": changed,
        "changed_device_count": len(changed),
        "diff_lines_added": added,
        "diff_lines_removed": removed,
    }


def startup_ok(directory, result, total):
    if "startup_ok_routers" in result:
        return result["startup_ok_routers"]
    if result["L1"] == "passed":
        return total
    markers = (
        "RQ1_FRR_READY",
        "Script file loaded and executed successfully",
        "RQ1_SRL_READY",
    )
    return sum(
        any(marker in text for marker in markers) or "\nRQ1_XR_READY\n" in text
        for path in directory.glob("boot-*.log")
        if (text := path.read_text())
    )


def predicate_deltas(current, previous):
    if previous is None:
        return {"predicates_fixed": [], "predicates_regressed": []}
    return {
        "predicates_fixed": sorted(
            key
            for key, status in current.items()
            if status == "passed" and previous.get(key) != "passed"
        ),
        "predicates_regressed": sorted(
            key
            for key, status in current.items()
            if status == "failed" and previous.get(key) == "passed"
        ),
    }


def trajectory(directory, result, spec, configs, total, previous, prior_configs):
    ok = startup_ok(directory, result, total)
    ping = {
        row["intent"]: row["status"] for row in rows(directory / "runtime-ping.json")
    }
    reachability = counts(
        [ping.get(intent.id, "not_run") for intent in ping_contract(spec).intents]
    )
    predicates = {}
    categories = defaultdict(list)
    for state, intent, observed in observations(directory, spec):
        status = observed["status"]
        predicates[f"{state}/{intent.id}"] = status
        category = {
            "adjacency": "adjacency",
            "route_next_hops": "route",
            "bgp_route": "route",
            "reachability": "reachability",
            "isolation": "policy",
            "route_policy": "policy",
            "waypoint": "policy",
        }[intent.property]
        categories[category].append(status)
        if not state.startswith("healthy"):
            categories["failover"].append(status)
    intent = counts(list(predicates.values()))
    static = []
    for path in sorted(directory.glob("static-*.json")):
        report = json.loads(path.read_text())
        static.extend(
            row["status"]
            for row in report["results"] + report.get("sanity", [])
            if row["status"] != "unsupported"
        )
    batfish = counts(static)
    if result["batfish"] == "unsupported":
        batfish = dict.fromkeys(("passed", "total", "pct"), "unsupported")
    prior = previous["predicate_statuses"] if previous is not None else None
    return {
        "startup_ok_routers": ok,
        "total_routers": total,
        "startup_pct": 100 * ok / total if total else None,
        **{f"reachability_{name}": value for name, value in reachability.items()},
        **{f"intent_{name}": value for name, value in intent.items()},
        **{f"batfish_{name}": value for name, value in batfish.items()},
        "intent_categories": {
            name: counts(categories[name])
            for name in ("adjacency", "route", "reachability", "policy", "failover")
        },
        "predicate_statuses": predicates,
        **predicate_deltas(predicates, prior),
        **changes(prior_configs, configs),
    }


def feedback(directory, result, spec):
    static = {}
    for path in sorted(directory.glob("static-*.json")):
        report = json.loads(path.read_text())
        static[path.stem] = {
            "status": report["status"],
            "coverage": report.get("coverage"),
            "sanity": [
                row for row in report.get("sanity", []) if row["status"] != "passed"
            ],
            "predicates": [
                row
                for row in report["results"]
                if row["status"] not in {"passed", "unsupported"}
            ],
        }
    static.update(
        {
            path.stem: {"status": "error", "error": path.read_text()}
            for path in sorted(directory.glob("static-*.error"))
        }
    )
    return {
        "startup_errors": result.get("startup_errors", {}),
        "runtime_error": result.get("runtime_error"),
        "runtime_error_cause": result.get("runtime_error_cause"),
        "startup_logs": {
            node: path.read_text()
            for node in result.get("startup_errors", {})
            if (path := directory / f"boot-{node}.log").is_file()
        },
        "batfish": {"status": result["batfish"], "states": static},
        "reachability_failures": [
            row
            for row in rows(directory / "runtime-ping.json")
            if row["status"] != "passed"
        ],
        "intent_failures": [
            {
                "state": state,
                "expected": intent.model_dump(mode="json", exclude_none=True),
                "observed": row,
            }
            for state, intent, row in observations(directory, spec)
            if row["status"] not in {"passed", "not_run"}
        ],
    }


def redact_feedback(value):
    """Remove fixture credentials embedded in logged management commands."""
    data = json.dumps(value, indent=2)
    return re.sub(r"(sshpass\s+-p\s+)(?:[^\s\\\"]+|\\\".*?\\\")", r"\1[redacted]", data)
