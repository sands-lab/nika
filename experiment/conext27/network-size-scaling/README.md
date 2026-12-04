# Network-size scaling

`report.py` reproduces the published cohort counts and the fault-weighted adjacent-size means from the two package aggregate tables; run `python3 code/report.py` from the package root. It has no external dependencies.

`collect-size-summary.py` collected the per-size results (use `--exclude-offline` for the sensitivity run), `evaluate-repeats.py` launched the repeat trials, and `run-v2-extension.py` collected the November 23 extension. `score-campus-offline.py` rescored the campus cases offline. `verify-scenarios.py` checks the scenarios on a live NIKA deployment.
