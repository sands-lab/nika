# Harness comparison (runs A and B)

`reproduce_headlines.py` prints the reported counts, means and bill total from the package CSV files and progress receipts. Run it with `python3 -B code/reproduce_headlines.py` from the package root.

`run-b/pilot.py` runs one trial against a pinned NIKA checkout. `run-b/meter.py` is the loopback relay that recorded Responses API usage and charged USD, `run-b/react_responses.py` launched ReAct with the Responses API, and `run-b/summarize_usage.py` summarized the bill. The Run A trials used the same NIKA runner through `nika/scripts`; their results are in the package.
