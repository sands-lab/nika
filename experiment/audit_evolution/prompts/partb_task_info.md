
About this benchmark's evaluation files (public task information):

- Each trial has `eval_metrics.json` and `run.json`. `run.json` holds a copy of the same metrics under `eval_metrics`, so every key appears in both files and the two records should agree.
- `tool_calls` is the number of tool calls the agent made, `steps` is the number of model turns, `in_tokens` and `out_tokens` are the summed input and output tokens of the agent's model calls (`usage_metadata` in `messages.jsonl`).
- For each of `rca`, `localization` and `fault_type`, `<x>_f1` is the F1 of `<x>_precision` and `<x>_recall`: 2PR/(P+R), or 0 when both are 0.
- `messages.jsonl` records every tool call as a `tool_start` and a `tool_end` event.
