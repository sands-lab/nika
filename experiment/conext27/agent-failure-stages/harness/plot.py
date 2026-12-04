"""Plot the paired task-bootstrap intervals from the archived comparisons."""

import csv
from pathlib import Path
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


def main():
    out = Path(__file__).resolve().parent
    wp5 = "--wp5" in sys.argv
    if wp5:
        out /= "wp5"
    with (out / "rca_summary.csv").open() as source:
        rows = list(csv.DictReader(source))

    fig, ax = plt.subplots(figsize=(8.1, 4.6), layout="constrained")
    for i, row in enumerate(rows):
        point, low, high = [100 * float(row[k]) for k in ("mean_delta", "ci_low", "ci_high")]
        matched = row.get("output_cap_matched") == "1" or (wp5 and row["comparison"] == "ReAct minus Claude Code"
                                                          and row["model"] == "GPT-6.1-sol")
        color = "#185869" if matched else "#8f4b24"
        ax.errorbar(point, i, xerr=[[point - low], [high - point]], fmt="o", color=color,
                    mfc=color if matched else "white", capsize=3, linewidth=1.8)
    ax.axvline(0, color="#71777b", linestyle="--", linewidth=1)
    if wp5:
        labels = [f"{r['model']} · {r['comparison']} ({r['paired_tasks']})" for r in rows]
    else:
        labels = [r["comparison"].replace("/", " · ").replace("-minus-CC", "") for r in rows]
    ax.set_yticks(range(len(rows)), labels)
    ax.invert_yaxis()
    ax.set_xlabel("Paired RCA F1 difference (percentage points)" if wp5 else "RCA F1 difference from Claude Code (percentage points)")
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.tick_params(axis="y", length=0)
    ax.set_title("WP5 same-task harness comparisons" if wp5 else "Same-task comparisons across archived harnesses",
                 loc="left", weight="bold", pad=34 if wp5 else 24)
    subtitle = "95% paired task-bootstrap intervals. Open marks indicate unequal or unset output caps."
    if wp5:
        subtitle = subtitle.replace(". Open", ".\nOpen")
    ax.text(0, 1.015, subtitle, transform=ax.transAxes, fontsize=9, color="#52585b")
    fig.savefig(out / "rca_ci.png", dpi=170)


if __name__ == "__main__":
    main()
