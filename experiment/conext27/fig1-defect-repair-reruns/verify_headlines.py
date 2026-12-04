"""Verify the released tables against the selected scored attempts."""

from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
import csv
import math

ROOT = Path(__file__).resolve().parents[1]


def rows(name):
    with (ROOT / name).open(newline="") as stream:
        return list(csv.DictReader(stream))


summary = rows("tables/summary.csv")
attempts = rows("trials/trials.csv")
replay = rows("tables/signature_replay.csv")
assert len(summary) == 30 and len(replay) == 60

by_cell = defaultdict(list)
logical = Counter()
for attempt in attempts:
    if attempt["selected_attempt"] != "true":
        continue
    config = attempt["config_id"].split("-")[0]
    case = attempt["case_key"]
    phase = attempt["edition"]
    logical[config, case, phase] += 1
    if attempt["status"] == "scored":
        by_cell[config, case, phase].append(float(attempt["rca_f1"]))

assert len(logical) == 60 and set(logical.values()) == {3}
assert len({row["trial_key"] for row in attempts}) == len(attempts)
for row in summary:
    config, case = row["configuration"], row["case_key"]
    for prefix, phase in (("pre", "original"), ("post", "repaired")):
        values = by_cell[config, case, phase]
        assert len(values) == int(row[prefix + "_scored"])
        assert math.isclose(mean(values), float(row[prefix + "_mean_rca_f1"]), abs_tol=0.00000051)
    assert math.isclose(mean(by_cell[config, case, "repaired"]) - mean(by_cell[config, case, "original"]),
                        float(row["delta_rca_f1"]), abs_tol=0.00000051)

for prefix in ("", "posthoc_"):
    eligible = [r for r in summary if r[prefix + "included_in_direction_rate"] == "true"]
    counts = Counter(r[prefix + "direction_status"] for r in eligible)
    expected = (17, 4, 1) if prefix else (17, 4, 4)
    assert tuple(counts[k] for k in ("agreement", "tie", "opposite")) == expected
    print(("Post-hoc" if prefix else "Original"), len(eligible), dict(sorted(counts.items())))

native_cases = {row["case_key"] for row in rows("configs/case_cohort.csv") if row["cohort"] == "wp3"}
for config in ("codex", "qwen", "opus"):
    cases = [r for r in summary if r["configuration"] == config and r["case_key"] in native_cases]
    means = [mean(mean(by_cell[config, r["case_key"], phase]) for r in cases)
             for phase in ("original", "repaired")]
    print(f"{config} non-attack means {means[0]:.3f} -> {means[1]:.3f}")

for cohort in ("wp3", "wp3b"):
    runs = [r for r in attempts if r["cohort"] == cohort and r["selected_attempt"] == "true"
            and r["config_id"] not in {"codex-original", "qwen-original"}]
    scored = sum(r["status"] == "scored" for r in runs)
    assert (scored, len(runs)) == ((94, 96) if cohort == "wp3" else (24, 24))
    print(f"{cohort} scored {scored}/{len(runs)} live slots")
    for missed in (r for r in runs if r["status"] != "scored"):
        print(f"Missing {missed['trial_key']} {missed['failure_class']}")

print("Pre-fix ceilings", sum(r["pre_ceiling_expected_up"] == "true" for r in summary))
assert sum(r["pre_ceiling_expected_up"] == "true" for r in summary) == 4
hits = [r for r in replay if r["k_to_zero"] == "true"]
assert {(r["configuration"], r["audit_arm"], r["pre_hits"], r["post_hits"]) for r in hits} == {
    ("codex", "qthink", "3", "0"), ("qwen", "qthink", "3", "0")
}
for r in hits:
    print(f"{r['audit_arm']} {r['configuration']} {r['case_key']} {r['pre_hits']} -> {r['post_hits']}")
