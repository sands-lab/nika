# Router vendor comparison, v1 cohort (21 cells, five faults)

`reproduce.py` checks the published cells and prints the headline means from the package CSV files; run `python3 code/reproduce.py` from the package root. It needs only the Python standard library.

`original/prepare-slice.py` built the admitted cohort, `original/evaluate-slice.py` ran the pinned evaluation of one trial with an optional `--run-config`, and `original/collect-slice-summary.py` collected the trial results.
