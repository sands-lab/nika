# Agent failure stages

`verify_headlines.py` checks the headline values and denominators against the package tables; run `python3 code/verify_headlines.py` from the unpacked package. It needs only Python 3 and makes no model calls.

The other scripts produced the labels. They expect a NIKA checkout at `nika/` and the 0.2.0 trajectories at `nika-trajectories/`.

| Outputs | Scripts |
| --- | --- |
| Stage labels and funnel | `s1.py` (tool targets to release resources), `run_static.py`, `static_s2.py`, `tighten.py` (stage gate), `outcomes.py`, `finish_wp1.py`, `plot_funnel.py` |
| Labeling inputs and oracle mapping | `make_labeling.py`, `map_oracle.py`, `inventory.py`, `trajectory.py`, `evidence.py` |
| Model labeling and blind review | `run_model.py`, `run_revised.py`, `opus_review.py`, `summarize_opus.py`, `validate_labels.py` |
| Witnesses and sensitivity analyses | `write_feasibility.py` (per-fault witness definitions), `witness_probes.txt`, `s2_sensitivity.py`, `historical_s2.py`, `window_review.py`, `summarize_window_review.py`, `classify_truncation.py` |
| Unclear-window review | `pilot_unclear.py`, `unclear_review.py`, `audit_unclear_windows.py`, `prepare_pilot.py` |
| Harness comparisons | `harness/*.py` |
| Conflict-check replay | `conflict-check/apply_decisions.py` |
| Reports and gates | `reports.py`, `verify_gate.py`, tests `test_*.py` |

`test_static_s2.py` uses the Oracle source at `f7d42af2` under `nika/`, with `src/nika/audit/` from `c98d1996` overlaid. Add `nika/src` to `PYTHONPATH` when running pytest. `verify_gate.py` also reads the trial trajectories.
