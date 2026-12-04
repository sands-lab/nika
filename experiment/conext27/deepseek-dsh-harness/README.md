# DeepSeek-V4-Pro with the DSH harness

`reproduce_table7.py` recomputes the DeepSeek-V4-Pro & DSH rows of Table 2 and Table 7 from `trials/trials.csv` and `configs/pricing-quote.json`; run `python3 -B code/reproduce_table7.py --check` from the package root. It needs only the Python standard library.

`nov23/scored-trial.py` ran one scored trial through the public `nika benchmark run` CLI and recorded billing receipts; host labels (`host-a` to `host-d`) select per-host memory limits. `nov23/merge-dsh-255.py` merged the 255 slot scores.
