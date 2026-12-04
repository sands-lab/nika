"""Preserve each active row of a RouterOS route observation."""

import re

from nika.net_env.contract import ValidationReport
from nika.net_env.vendor_validation import _route_next_hops

_UNNUMBERED_ROUTE = re.compile(r"(?m)^(?![ \t]*\d+[ \t])(?=[^\r\n]*\bdst-address=)")


def preserve_routeros_next_hops(contract, report):
    expectations = {
        intent.id: intent.route_next_hops
        for intent in contract.intents
        if intent.route_next_hops is not None
    }
    rows = []
    for row in report.results:
        evidence = row.evidence
        verdict = expectations.get(row.intent)
        platform = evidence.get("platform_verifier", row.verifier)
        if (
            verdict is not None
            and platform == "routeros-runtime"
            and row.status in {"passed", "failed"}
        ):
            output = evidence["output"]
            if len(_UNNUMBERED_ROUTE.findall(output)) > 1:
                numbered = _UNNUMBERED_ROUTE.sub("0 ", output)
                hops = _route_next_hops(numbered, "routeros", verdict.prefix)
                if hops != set(evidence["observed_next_hops"]):
                    passed = bool(hops) and hops == set(verdict.next_hops)
                    row = row.model_copy(
                        update={
                            "status": "passed" if passed else "failed",
                            "reason": None
                            if passed
                            else "Observed next hops differ from the original requirement",
                            "evidence": {
                                **evidence,
                                "observed_next_hops": sorted(hops),
                            },
                        }
                    )
        rows.append(row)
    if tuple(rows) == report.results:
        return report
    return ValidationReport.from_results(
        contract,
        report.verifier,
        rows,
        sanity=report.sanity,
        metadata=report.metadata,
    )
