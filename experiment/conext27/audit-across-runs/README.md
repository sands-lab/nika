# Audit across runs

`reproduce.py` recomputes all 33 official rows of the audit-scaling table from the package's replay journals, card inventory, memberships and 22 detection matrices, and checks them against the formal table. Run `python3 code/reproduce.py` from the package root; it needs only the Python standard library.

`original/` holds the analysis code. `review/recompute.py` reproduces the independent review scores and `finalize_review.py` publishes the formal table, overlay and candidate ledger; both read the restored audit archive at `audit-archive/`. `scaling.py`, `replay_wp6_matrices.py`, `score_wp6_progress.py`, `review_wp6_cards.py` and `prepare_pilot.py` replay and score the per-run matrices. `offline/` computes precision at k = 10. The two `auditlib` copies (`gpt/`, `qthink/`) are the audit pipelines used by the two audit models; they read the model API key from the file named by `LLM_API_KEY_FILE`.
