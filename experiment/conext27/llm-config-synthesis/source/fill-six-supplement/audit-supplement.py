"""Cross-check supplement scores and original-figure export hashes."""

import hashlib
import json
from pathlib import Path


STAGE = Path(__file__).resolve().parent
ROOT = STAGE.parent
CELLS = (
    "enterprise-sonic",
    "enterprise-srl",
    "campus-sonic",
    "campus-srl",
    "clos2-iosxr",
    "isp-isis-iosxr",
)
UNCHANGED_CONTROL_CHECK = {
    "enterprise-sonic": "reach.backup.br1.hq",
    "enterprise-srl": "reach.backup.br1.hq",
    "campus-sonic": "adj.router_core_1.router_core_2",
    "campus-srl": "adj.router_core_1.router_core_2",
    "clos2-iosxr": "reach.client_2_1.web_3",
}


def read(path):
    return json.loads(path.read_text())


def count_report(path):
    rows = read(path)["results"]
    return sum(row["status"] == "passed" for row in rows), len(rows)


def audit_round(path, spec_hash):
    result = read(path)
    folder = path.parent
    assert result["spec_sha256"] == spec_hash, path
    cleanup = folder / "cleanup.json"
    if cleanup.exists():
        observed = read(cleanup)
        assert observed.get("remaining_containers") == [], cleanup
        assert observed.get("remaining_networks") == [], cleanup
    live = all(result[f"L{i}"] == "passed" for i in (1, 2, 3))
    if live:
        ping, total = count_report(folder / "runtime-ping.json")
        assert ping == total > 0, path
        assert total == result["reachability_total"], path
        passed, count = 0, 0
        for report in folder.glob("runtime-*.json"):
            if report.name == "runtime-ping.json":
                continue
            n, d = count_report(report)
            assert n == d, report
            passed += n
            count += d
        assert passed == result["intent_passed"] > 0, path
        assert count == result["intent_total"], path
        startup = read(folder / "startup.json")
        assert startup["startup_ok_routers"] == result["total_routers"], path
    return {
        "round": int(folder.name.split("-")[1]),
        "live_pass": live,
        "batfish": result["batfish"],
        "status": result["status"],
        "intent_passed": result.get("intent_passed"),
        "intent_total": result.get("intent_total"),
        "total_wall_s": result.get("total_wall_s"),
        "receipt": str(path.relative_to(STAGE)),
    }


def audit_cell(key):
    directory = STAGE / key
    spec = directory / "spec.json"
    if not spec.exists():
        return {"systems": {}}
    spec_hash = hashlib.sha256(spec.read_bytes()).hexdigest()
    result = {"systems": {}}
    for system in ("netdojo", "opus", "gpt"):
        paths = sorted((directory / system).glob("round-*/result.json"))
        if not paths:
            continue
        rounds = [audit_round(path, spec_hash) for path in paths]
        assert [row["round"] for row in rounds] == list(range(len(rounds)))
        first = next((row["round"] for row in rounds if row["live_pass"]), None)
        assert first is None or first == len(rounds) - 1
        result["systems"][system] = {
            "first_live_pass": first,
            "budget_exhausted": first is None
            and len(rounds) == 9
            and rounds[-1]["status"] == "evaluated",
            "rounds": rounds,
        }
    control = directory / "negative-control/result.json"
    if control.exists():
        evidence = read(control)
        healthy = control.parent / "runtime-healthy.json"
        rows = read(healthy)["results"] if healthy.exists() else []
        rejected = any(
            row["intent"] == evidence["expected_failure"] and row["status"] == "failed"
            for row in rows
        )
        unchanged = any(
            row["intent"] == UNCHANGED_CONTROL_CHECK[key] and row["status"] == "passed"
            for row in rows
        )
        assert evidence["control_passed"] == (evidence["L1"] == "passed" and rejected)
        result["negative_control"] = {
            "passed": evidence["control_passed"],
            "expected_live_rejection": evidence["expected_failure"],
            "unchanged_check": UNCHANGED_CONTROL_CHECK[key],
            "unchanged_check_passed": unchanged,
            "batfish": evidence["batfish"],
            "receipt": str(control.relative_to(STAGE)),
        }
    return result


def main():
    for line in (STAGE / "principal-export-hashes.txt").read_text().splitlines():
        digest, relative = line.split(maxsplit=1)
        assert hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() == digest
    report = {
        "principal_exports_match": True,
        "cells": {key: audit_cell(key) for key in CELLS},
    }
    (STAGE / "receipt-audit.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
