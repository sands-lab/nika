# Fig. 1 defect-repair reruns

`verify_headlines.py` checks the published numbers against the attempts table, and `signature-extension/verify.py` checks the supplemental counts; run both from the package root. They read only packaged CSV files.

The remaining scripts produced the inputs. `compile-r1-metrics.py` compiled the rerun metrics from the 0.2.0 trajectories at `nika-trajectories/`. `replay_frozen.py` and `signature-extension/replay_frozen_extension.py` replayed the frozen audit matchers from `audit-archive/` against a NIKA checkout at `nika/`; `signature-extension/witness.py` and `assemble_replay.py` parsed and assembled those replays. `analysis/` holds the ARP evidence parsers, and `review.py` validated the edition-comparison results.
