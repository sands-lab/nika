# GPT-6.1-Sol with Claude Code and ReAct (Run B3)

`reproduce_table7.py` recomputes the two GPT-6.1-Sol rows of Table 7 from the package alone; run `python3 code/reproduce_table7.py --check` from the package root. It needs only the Python standard library.

`run-b3/` holds the run code: `trial.py` (one slot: meter, bridge and the NIKA command), `meter.py` (loopback Responses relay and spend ledger) and `react_responses.py` (ReAct launcher with the Responses API). `trial.py` selects per-host engine paths by host label (`host-a`, `host-b`).
