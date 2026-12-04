"""Extract evidence steps from the pinned Oracle implementation offline."""

import json
from pathlib import Path

import yaml

from nika.agents.oracle.plan import describe_plans, row_plans
from nika.workflows.benchmark.trials import case_key_for_row


def main():
    mapping = {}
    for revision in "AB":
        cases = yaml.safe_load(Path(f"inputs/test-{revision}.yaml").read_text())["cases"]
        for case in cases:
            if not case.get("root_causes"):
                continue
            key = case_key_for_row(case)
            try:
                plays = describe_plans(row_plans(case, release="0.2.0"))
                mapping[f"{revision}/{key}"] = {
                    "plans": [
                        {"problem": play["fault_type"], "steps": [
                            {k: step[k] for k in ("step", "purpose", "expect") if k in step}
                            for step in play["steps"] if step.get("evidence")
                        ]}
                        for play in plays
                    ],
                }
            except Exception as exc:
                mapping[f"{revision}/{key}"] = {
                    "fault_types": sorted({cause["fault_type"] for cause in case["root_causes"]}),
                    "error": f"{type(exc).__name__}: {exc}",
                }
    Path("oracle_evidence.json").write_text(json.dumps(mapping, indent=2) + "\n")
    for key, record in mapping.items():
        if "error" in record:
            print(key, record)


if __name__ == "__main__":
    main()
