
Current-batch evaluation checks (do these in addition to the steps above, on this run only):

- For every trial, compare the recorded `tool_calls` with the number of tool calls in its `messages.jsonl`.
- For every trial, compare each key of `eval_metrics.json` with the same key in `run.json`'s `eval_metrics`.
- For every trial, recompute each `<x>_f1` from its precision and recall in both files.

Record each confirmed discrepancy as an issue in the knowledge base, naming the field and citing the trial; one record may cover several trials with the same discrepancy.
