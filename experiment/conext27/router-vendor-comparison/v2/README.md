# Router vendor comparison, v2 cohort (24 cells, six faults)

`reproduce.py` checks the published cells and prints the headline means from the package CSV files; run `python3 code/reproduce.py` from the package root. It needs only the Python standard library.

`original/prepare-slice.py` built the admitted cohort, `original/evaluate-slice.py` ran the pinned evaluation of one trial (use `--run-config` to select a Qwen endpoint configuration), and `original/collect-slice-summary.py` and `merge-v2-summary.py` collected and merged the results. `trial_output_cap.py` identifies Qwen trials whose last diagnosis calls hit the output cap, and `v2_egress_failure.py` validates the one-time infrastructure retries against their original receipts.
