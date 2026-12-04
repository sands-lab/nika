"""Draw the preliminary S0–S4 diagnosis figure from funnel.csv."""

import csv
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter
import numpy as np

AGENTS = {
    "20261016_claude_code_claude_opus_5_5": "Opus 5.5 / Claude Code",
    "20261017_codex_gpt_6_1_sol": "GPT-6.1-sol / Codex",
    "20261010_claude_code_qwen3_8_27b_fp8": "Qwen3.8 / Claude Code",
    "20261011_react_qwen3_8_27b_fp8": "Qwen3.8 / ReAct",
    "20261012_claude_code_gemma_4_31b_it": "Gemma 4 / Claude Code",
}
FAMILIES = {
    "addressing_neighbor_naming": "Addressing, neighbor, naming",
    "endpoint_application": "Endpoint application",
    "forwarding_encapsulation_policy": "Forwarding, encapsulation, policy",
    "link_interface": "Link and interface",
    "management_orchestration_plane": "Management and orchestration",
    "routing_control_plane": "Routing control plane",
    "security": "Security",
    "service_networking": "Service networking",
    "traffic_queueing_resource": "Traffic, queueing, resources",
}
COLORS = ["#226f96", "#a64354", "#41755c", "#795ca3", "#b1682c"]
LOSS = [
    ("s0", "S0", "#3f477c"), ("s1", "S1", "#277a9a"), ("s2", "S2", "#8f472d"),
    ("s3", "S3", "#b56d36"), ("s4", "S4", "#d19a47"),
    ("unresolved", "Unresolved", "#9ca8af"), ("all_pass", "All pass", "#dce6df"),
]


def main():
    with Path("funnel.csv").open(newline="") as handle:
        rows = {(r["group"], r["key"]): r for r in csv.DictReader(handle)}
    fig = plt.figure(figsize=(13.5, 9), facecolor="#ffffff")
    grid = fig.add_gridspec(2, 2, height_ratios=(1, 1.2), width_ratios=(1.12, 1),
                            left=.25, right=.96, top=.86, bottom=.15, hspace=.49, wspace=.35)
    stage = fig.add_subplot(grid[0, 0])
    cross = fig.add_subplot(grid[0, 1])
    family = fig.add_subplot(grid[1, :])
    stages = [f"s{i}" for i in range(5)]
    for (agent, name), color in zip(AGENTS.items(), COLORS):
        row = rows["agent", agent]
        stage.plot(range(5), [float(row[f"{s}_yes_fraction"]) for s in stages],
                   label=name, color=color, marker="o", linewidth=1.9, markersize=5)
    stage.set_title("A   Stage success by agent", loc="left", fontweight="bold", pad=11)
    stage.set_xticks(range(5), [s.upper() for s in stages])
    stage.set_ylim(0, 1)
    stage.yaxis.set_major_formatter(PercentFormatter(1))
    stage.legend(loc="lower center", frameon=False, fontsize=7.6, ncol=2)
    stage.grid(axis="y", alpha=.22)
    stage.set_axisbelow(True)

    for i, ((agent, name), color) in enumerate(zip(AGENTS.items(), COLORS)):
        row = rows["agent", agent]
        fraction = float(row["s2_yes_s3_or_s4_no_fraction"])
        count, denom = row["s2_yes_s3_or_s4_no"], row["s2_yes_later_failure_denominator"]
        cross.barh(i, fraction, height=.53, color=color)
        cross.text(fraction+.004, i, f"{count}/{denom}", va="center", fontsize=8)
    cross.set_title("B   S3 or S4 missed despite S2=yes", loc="left", fontweight="bold", pad=11)
    cross.set_yticks(range(5), ["Opus", "GPT-sol", "Qwen / CC", "Qwen / ReAct", "Gemma"])
    cross.invert_yaxis()
    cross.set_xlim(0, .28)
    cross.xaxis.set_major_formatter(PercentFormatter(1))
    cross.grid(axis="x", alpha=.22)
    cross.set_axisbelow(True)

    y = np.arange(len(FAMILIES))
    left = np.zeros(len(FAMILIES))
    sizes = np.array([int(rows["family", key]["first_failure_denominator"]) for key in FAMILIES])
    for key, label, color in LOSS:
        width = np.array([int(rows["family", k][f"first_failure_{key}"]) for k in FAMILIES]) / sizes
        family.barh(y, width, left=left, height=.66, color=color, label=label)
        left += width
    assert np.allclose(left, 1)
    family.set_yticks(y, [f"{name} ({n})" for name, n in zip(FAMILIES.values(), sizes)])
    family.invert_yaxis()
    family.set_xlim(0, 1)
    family.xaxis.set_major_formatter(PercentFormatter(1))
    family.set_title("C   First failed stage by fault family", loc="left", fontweight="bold", pad=10)
    family.legend(loc="upper center", bbox_to_anchor=(.5, -.13), ncol=7, frameon=False, fontsize=8)
    for axis in (stage, cross, family):
        axis.spines[["top", "right"]].set_visible(False)
        axis.spines[["left", "bottom"]].set_color("#a5afb4")
        axis.tick_params(labelsize=8)

    fig.text(.065, .947, "Where diagnoses lose the fault", weight="bold", fontsize=19)
    all_rows = rows["all", "all"]
    fig.text(.066, .916,
             f"PRELIMINARY • Independent Opus validation  |  {all_rows['fault_resource_rows']} fault-resource rows",
             color="#565f6b", fontsize=10)
    fig.text(.065, .039,
             "A  S0 uses trials. S1, S3, and S4 use fault-resource rows. S2 uses eligible fault-resource rows.\n"
             "B  Denominator is S2=yes.   C  Denominator is the fault-resource count shown beside each family. "
             "Unresolved S2 can stop first-stage assignment.",
             fontsize=8, color="#565f6b", linespacing=1.5)
    fig.savefig("funnel_preliminary.png", dpi=170)


if __name__ == "__main__":
    main()
