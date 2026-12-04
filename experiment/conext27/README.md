# CoNEXT'27 experiments

Use this index to reproduce the reported results from the frozen packages under `NIKA/CoNEXT27-Experiments/` on Google Drive. Copy the listed scripts from the repository folder into the package's `code/` directory, preserving subdirectories, then run the commands from the unpacked package root. Analysis and plotting live in the separate `network-benchmark-experiments` repository under `conext27-paper/`.

| NIKA folder | Paper figure or table | Drive package | Entry command |
| --- | --- | --- | --- |
| [fig1-defect-repair-reruns](fig1-defect-repair-reruns/) | Figure 1 (`fig:motivation-repair`) | `fig1-defect-repair-reruns` | `python3 code/verify_headlines.py` and `python3 code/signature-extension/verify.py` |
| [audit-across-runs](audit-across-runs/) | `fig:audit-results`, `fig:audit-replay` | `audit-across-runs` | `python3 code/reproduce.py` |
| [agent-failure-stages](agent-failure-stages/) | `fig:failures` | `agent-failure-stages` | `python3 code/verify_headlines.py` |
| [router-vendor-comparison/v1](router-vendor-comparison/v1/) and [v2](router-vendor-comparison/v2/) | Router-platform results (`sec:eval:boundaries`) and CLI error rates (`fig:failures`) | `router-vendor-comparison-v1` and `router-vendor-comparison`, respectively | `python3 code/reproduce.py` in each package |
| [network-size-scaling](network-size-scaling/) | `fig:scale` | `network-size-scaling` | `python3 code/report.py` |
| [harness-comparison](harness-comparison/) | `tab:agents`, `tab:agent-details` | `harness-comparison` | `python3 code/reproduce_headlines.py` |
| [harness-qwen38-codex-rerun](harness-qwen38-codex-rerun/) | `tab:agents` | `harness-comparison-v2/wp5-harness-supplement-a3` | `python3 code/finalize_a3.py --input . --output reproduced` |
| [harness-gpt61-cc-react-rerun](harness-gpt61-cc-react-rerun/) | `tab:agents` | `harness-gpt61-cc-react-rerun` | `python3 code/reproduce_table7.py --check` |
| [deepseek-dsh-harness](deepseek-dsh-harness/) | `tab:agents`, `tab:agent-details` | `deepseek-dsh-harness` | `python3 code/reproduce_table7.py --check` |
| [deepseek-react-openrouter](deepseek-react-openrouter/) | `fig:failures` | `deepseek-react-openrouter` | `python3 code/reproduce.py` |
| [llm-config-synthesis](llm-config-synthesis/) | `fig:synthesis-eval` | `llm-config-synthesis` | Extract `trajectories.tar.zst` into `source-data/`, then run `python3 code/make_tables.py source-data reproduced`. |
| Drive package only | Audit pilot | `audit-test-time-scaling` | See the package README. |
| Drive package only | Skill-evolution pilot | `agent-skill-evolution` | See the package README. |
| [../snapshot_reset](../snapshot_reset/) | `fig:snapshots`, Table 2 | `snapshot-reset` | See the snapshot-reset analysis in `conext27-paper/`. |
