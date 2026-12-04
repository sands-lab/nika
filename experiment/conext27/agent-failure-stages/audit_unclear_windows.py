"""Compare each unclear prompt window to the archived diagnosis outputs."""

from collections import Counter, defaultdict
import json

from run_model import RUN
from run_static import read_csv, write_csv
from static_s2 import POLICY, authored_command, candidate_calls, output_text, command_text
from trajectory import ROOT, read_calls
from evidence import TOOLS, ROOT_ONLY, COMMAND_ECHO
from unclear_review import PILOT


def main():
    fields = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    output = []
    counts = defaultdict(Counter)
    for row in read_csv(PILOT / "unclear_reasons.csv"):
        job = row["job"]
        original = json.loads((RUN / "jobs" / job / "packet.json").read_text())
        path = ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"] / "messages.jsonl"
        calls = read_calls(path)
        first_write = next((c.row for c in calls if authored_command(c)), float("inf"))
        calls = [c for c in calls if c.tool in TOOLS and c.row < first_write
                 and not ROOT_ONLY.search(command_text(c)) and not COMMAND_ECHO.search(command_text(c))]
        raw = {line: output_text(text) for c in calls for line, text in c.outputs}
        shown_blocks = {o["row"]: o["text"] for a in original["tool_window"] for o in a["outputs"]}
        fault = row["fault_type"]
        candidates = candidate_calls(calls, fault, fields[fault]["family"])
        candidate_rows = {line for c in candidates for line, _ in c.outputs}
        archive_truncated = sorted(line for line, text in raw.items()
                                   if line in candidate_rows and POLICY.truncated_regex.search(text))
        packet_clipped = sorted(line for line, text in shown_blocks.items()
                                if line in candidate_rows and "WP1: intervening output omitted" in text)
        omitted = sorted(candidate_rows - shown_blocks.keys())
        output.append({
            "job": job, "fault_type": fault, "category": row["category"],
            "archive_truncated_candidate_rows": json.dumps(archive_truncated),
            "packet_clipped_candidate_rows": json.dumps(packet_clipped),
            "candidate_output_rows_outside_window": json.dumps(omitted),
            "source_candidate_output_count": len(candidate_rows),
        })
        data = counts[row["category"]]
        data["unclear"] += 1
        data["harness_truncated"] += bool(archive_truncated)
        data["packet_excerpt"] += bool(packet_clipped)
        data["rows_omitted"] += bool(omitted)
    write_csv(PILOT / "window_audit.csv", list(output[0]), output)
    lines = [
        "", "## Archive and packet checks", "",
        "The table counts trials with at least one broad fault-related output showing each condition. "
        "The columns overlap. A missing or clipped candidate is a reason to inspect the row, and its presence does not prove that the row holds a witness.",
        "", "| Primary reason | Unclear | Archive truncation | WP1 excerpt | Candidate outside window |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for category, stat in sorted(counts.items()):
        lines.append(f'| {category.replace("_", " ")} | {stat["unclear"]} | {stat["harness_truncated"]} | '
                     f'{stat["packet_excerpt"]} | {stat["rows_omitted"]} |')
    totals = sum(counts.values(), Counter())
    lines += [
        f'| All | {totals["unclear"]} | {totals["harness_truncated"]} | {totals["packet_excerpt"]} | {totals["rows_omitted"]} |',
        "", "See `window_audit.csv` for the original row numbers.",
        "The expanded packet can recover WP1 omissions and excerpts. It cannot recover a result that the original harness truncated.",
    ]
    path = PILOT / "reason_analysis.md"
    prior = path.read_text().split("\n## Archive and packet checks\n", 1)[0].rstrip()
    path.write_text(prior + "\n" + "\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
