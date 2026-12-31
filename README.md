<div align="center">

<img src="./assets/images/nika-banner-light.svg#gh-light-mode-only" alt="NIKA" width="100%"/>
<img src="./assets/images/nika-banner.svg#gh-dark-mode-only" alt="NIKA" width="100%"/>

<br />

[✨ Features](#-features) ·
[🤖 Overview](#-overview) ·
[📦 Installation](#-installation) ·
[🚀 Quick start](#-quick-start) ·
[📖 Learn more](#-learn-more) ·
[📄 Docs](docs/README.md) ·
[🌐 Website](https://sands-lab.github.io/nika/) ·
[📚 Cite](#-citation)

[![ArXiv Link](https://img.shields.io/badge/arXiv-2512.16381-red?logo=arxiv)](https://arxiv.org/abs/2512.16381)
[![Project Page](https://img.shields.io/badge/-Project%20Page-1E88E5?logo=googlechrome&logoColor=white&labelColor=24292f)](https://sands-lab.github.io/nika/)
[![Slack](https://img.shields.io/badge/-Join%20Slack-4A154B?logo=data%3Aimage%2Fsvg%2Bxml%3Bbase64%2CPHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI%2BPHBhdGggZmlsbD0iI2ZmZiIgZD0iTTUuMDQyIDE1LjE2NWEyLjUyOCAyLjUyOCAwIDAgMS0yLjUyIDIuNTIzQTIuNTI4IDIuNTI4IDAgMCAxIDAgMTUuMTY1YTIuNTI3IDIuNTI3IDAgMCAxIDIuNTIyLTIuNTJoMi41MnYyLjUyek02LjMxMyAxNS4xNjVhMi41MjcgMi41MjcgMCAwIDEgMi41MjEtMi41MiAyLjUyNyAyLjUyNyAwIDAgMSAyLjUyMSAyLjUydjYuMzEzQTIuNTI4IDIuNTI4IDAgMCAxIDguODM0IDI0YTIuNTI4IDIuNTI4IDAgMCAxLTIuNTIxLTIuNTIydi02LjMxM3pNOC44MzQgNS4wNDJhMi41MjggMi41MjggMCAwIDEtMi41MjEtMi41MkEyLjUyOCAyLjUyOCAwIDAgMSA4LjgzNCAwYTIuNTI4IDIuNTI4IDAgMCAxIDIuNTIxIDIuNTIydjIuNTJIOC44MzR6TTguODM0IDYuMzEzYTIuNTI4IDIuNTI4IDAgMCAxIDIuNTIxIDIuNTIxIDIuNTI4IDIuNTI4IDAgMCAxLTIuNTIxIDIuNTIxSDIuNTIyQTIuNTI4IDIuNTI4IDAgMCAxIDAgOC44MzRhMi41MjggMi41MjggMCAwIDEgMi41MjItMi41MjFoNi4zMTJ6TTE4Ljk1NiA4LjgzNGEyLjUyOCAyLjUyOCAwIDAgMSAyLjUyMi0yLjUyMUEyLjUyOCAyLjUyOCAwIDAgMSAyNCA4LjgzNGEyLjUyOCAyLjUyOCAwIDAgMS0yLjUyMiAyLjUyMWgtMi41MjJWOC44MzR6TTE3LjY4OCA4LjgzNGEyLjUyOCAyLjUyOCAwIDAgMS0yLjUyMyAyLjUyMSAyLjUyNyAyLjUyNyAwIDAgMS0yLjUyLTIuNTIxVjIuNTIyQTIuNTI3IDIuNTI3IDAgMCAxIDE1LjE2NSAwYTIuNTI4IDIuNTI4IDAgMCAxIDIuNTIzIDIuNTIydjYuMzEyek0xNS4xNjUgMTguOTU2YTIuNTI4IDIuNTI4IDAgMCAxIDIuNTIzIDIuNTIyQTIuNTI4IDIuNTI4IDAgMCAxIDE1LjE2NSAyNGEyLjUyNyAyLjUyNyAwIDAgMS0yLjUyLTIuNTIydi0yLjUyMmgyLjUyek0xNS4xNjUgMTcuNjg4YTIuNTI3IDIuNTI3IDAgMCAxLTIuNTItMi41MjMgMi41MjYgMi41MjYgMCAwIDEgMi41Mi0yLjUyaDYuMzEzQTIuNTI3IDIuNTI3IDAgMCAxIDI0IDE1LjE2NWEyLjUyOCAyLjUyOCAwIDAgMS0yLjUyMiAyLjUyM2gtNi4zMTN6Ii8%2BPC9zdmc%2B&labelColor=24292f)](https://sands-lab.github.io/nika/community/)
[![Open Telco AI](https://img.shields.io/badge/-Open%20Telco%20AI-00AEEF?logo=gsma&logoColor=white&logoSize=auto&labelColor=24292f)](https://www.open-telco.ai/resources/nika/)
[![Hugging Face](https://img.shields.io/badge/%F0%9F%A4%97-Hugging%20Face-FFD21E?labelColor=24292f)](https://huggingface.co/datasets/nika-bench/nika-trajectories)

</div>

## ❓ What is NIKA?

**NIKA (Network Incident Benchmark for AI Agents)** evaluates how well agents diagnose network incidents. Each agent investigates a running network, inspects devices and telemetry, and submits a diagnosis. NIKA scores incident detection, localization and root-cause diagnosis separately.

<p align="center">
  <a href="https://sands-lab.github.io/nika/leaderboard/#gh-light-mode-only"><img src="./assets/images/nika-leaderboard-banner-light.svg#gh-light-mode-only" alt="🏆 NIKA Leaderboard: compare agents and submit your own" width="432"/></a>
  <a href="https://sands-lab.github.io/nika/leaderboard/#gh-dark-mode-only"><img src="./assets/images/nika-leaderboard-banner-dark.svg#gh-dark-mode-only" alt="🏆 NIKA Leaderboard: compare agents and submit your own" width="432"/></a>
</p>

## ✨ Features

- **Network emulators:** Use NIKA with [Kathará](https://www.kathara.org/) or [Containerlab](https://containerlab.dev/) to run live [networks](docs/operations/network-scenarios.md) without physical hardware.
- **Multi-vendor routers:** Run network environments on routers from different vendors, or [add your own router](docs/operations/multi-vendor-routers.md).
- **Pre-built tasks:** Troubleshoot network incidents without building the setup yourself. NIKA deploys the network and injects the [faults](docs/operations/failures.md).
- **Bring your AI agent:** Use the included Claude Code, Codex, or LangGraph agents, or [connect your own harness](docs/agents/custom-agents.md).
- **Agent sandboxing:** Run every agent in an [isolated sandbox](docs/operations/agent-sandbox.md), with controlled access to the network, filesystem, and tools.
- **Fair evaluation:** Evaluate incident detection, localization, and diagnosis under reproducible conditions, and [submit your results](docs/benchmarks/leaderboard-submission.md) to the leaderboard.
- **MCP network telemetry:** Give agents access to [network diagnostic tools](docs/agents/mcp-servers.md), telemetry, and router and switch CLIs.
- **Parallel and remote execution:** Run isolated sessions in parallel to speed up evaluations, or deploy the network on a [remote server](docs/operations/remote.md).
- **Session inspection:** Review agent actions, logs, and scores in the browser with [`nika inspect`](docs/operations/session-inspect.md).
- **NIKA SDK:** [Create benchmark tasks](docs/development/creating-benchmark-tasks.md) with new network environments, traffic patterns, and faults.

## 🤖 Overview

![NIKA Architecture](./assets/images/architecture.png)

Each benchmark task specifies a network, its faults and workload, and a diagnosis objective. NIKA deploys the network, runs the incident, connects the agent to the environment and [evaluates its submission](docs/benchmarks/evaluation-pipeline.md).

## 📦 Installation

### Prerequisites

- Linux with Python 3.12+, `curl`, `git`, and `sudo`.
- [Docker Engine](https://docs.docker.com/engine/install/).
- The host `vrf` kernel module. On Ubuntu, install it with `sudo apt-get install linux-modules-extra-$(uname -r)`.
- KVM (`/dev/kvm`) and kernel 6.8 or later for AgentENV, the default sandbox runtime. The host must allow loading the `ublk_drv` kernel module and running a privileged Docker container with access to `/dev`.

### Install NIKA

Choose a runtime your host supports. The command below sets up AgentENV. See the sandbox guide for [Docker Sandboxes and E2B cloud](docs/operations/agent-sandbox.md#choose-a-sandbox-runtime).

```shell
git clone https://github.com/sands-lab/nika.git
cd nika
./scripts/install.sh --with-agentenv
```

The installer keeps NIKA's tools in `.venv/` and `.nika_cache/` and starts AgentENV on your host.

See [installation options](docs/operations/installation.md), [remote execution](docs/operations/remote.md) or [troubleshooting](docs/operations/troubleshooting.md).

## 🚀 Quick start

### Choose and configure an agent

This example uses LangGraph with OpenAI. Run settings live in `config/nika.yaml` (created from `config/nika.example.yaml` and updated by `nika config set`), while API keys stay in `.env`. Set `OPENAI_API_KEY` in `.env`. Model requests may incur charges. For other providers, see [Choose and run an agent](docs/agents/agent-implementations.md).

Activate the installed environment and select the agent and model. If you set `UV_PROJECT_ENVIRONMENT`, activate that directory instead of `.venv`.

```shell
source .venv/bin/activate
nika agent list
nika config set agent.type=byo.langgraph agent.provider=openai agent.model=gpt-5-mini
nika config show
```

### Run a task

Run a link failure in a small data center network, then open the dashboard to review the investigation and scores.

```shell
nika agent run --problem dc_clos_s_link_down
nika inspect
```

NIKA closes the environment and saves the results when the run finishes. To explore other tasks, use `nika case browse`. The `--problem` option takes a [task label](docs/operations/cli-reference.md#nika-agent).

![NIKA Inspect timeline: model reasoning, MCP tool calls, and a selected router command with its output](./assets/images/nika-inspect-timeline.png)

To evaluate the same agent on every mandatory Test task, review the [release requirements](docs/benchmarks/benchmark-configuration.md) and allow for multiple model calls per task. [Optional vendor-twin tasks](docs/benchmarks/benchmark-configuration.md#optional-vendor-twin-tasks) run only when you select them.

```shell
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run
nika eval summary --result_dir results/my-run
```

### Interactive shell

Run `nika` and enter `/tasks` to browse tasks or `/run` to choose a task and an agent. Type `/` to see all [shell commands](docs/operations/tui.md).

![NIKA interactive shell with the active agent profile and command menu](./assets/images/nika-tui-home.png)

## 📖 Learn more

[Documentation](docs/README.md) · [CLI reference](docs/operations/cli-reference.md) · [Contributing](specs/README.md) · [Slack](https://sands-lab.github.io/nika/community/) · [GitHub issues](https://github.com/sands-lab/nika/issues)

## Network management benchmarks

NIKA is part of a growing ecosystem. The table below compares NIKA with other benchmarks in terms of their focus, agent interactivity, variety, scale, and realism. NIKA runs agents against executable network incidents with live interaction.

| Benchmark | Description | Variety | Scale | Environment Realism | Type | Best for |
|---|---|:---:|:---:|:---:|:---:|---|
| **[NIKA](https://sands-lab.github.io/nika)** | Live network troubleshooting | ⭐️⭐️⭐️ <br> [Registered failures](docs/operations/failures.md) <br> [Network environments](docs/operations/network-scenarios.md) | ⭐️⭐️ <br> [Coverage matrix](specs/generated/coverage-matrix.md) | ⭐️⭐️⭐️ <br> ✔ Kathará/Containerlab emulation <br> ✔ Vendor CLIs & telemetry tools | 🟢 Online | Agentic evals |
| [NetOpsBench](https://github.com/NetX-lab/NetOpsBench) | Live network troubleshooting | ⭐️ <br> 13 fault types <br> 1 network type | ⭐️⭐️ <br>~600 incident variants | ⭐️⭐️⭐️ <br> ✔ Containerlab emulation <br> ✔ Vendor CLIs & telemetry tools | 🟢 Online | Agentic evals |
| [NetArena](https://github.com/Froot-NetSys/NetArena) | Network operations | ⭐️ <br> 3 setups, 5 fault types | ⭐️⭐️⭐️ <br> ~9,000 variants | ⭐️⭐️ <br>Mininet <br> Basic netutils (e.g., ping) | 🟢 Online | Large-scale synthetic variants for ML |
| [NetConfEval](https://github.com/RedHatResearch/conext24-NetConfEval) | Basic network configuration | ⭐️ <br> Reachability, waypoint, load balancing on 8x topologies | ⭐️⭐️⭐️ <br> ~3,000 variants | ⭐️ <br> Simple offline validator | 🔴 Offline / Static | Basic LLM config-generation capability |
| [Cornetto](https://arxiv.org/abs/2604.22513) | Config-repair with formal verification | ⭐️⭐️ <br> 50 fault types, misconfigurations only | ⭐️⭐️ <br> 231 scenarios, 20-754x topology size | ⭐️⭐️ <br> Batfish | 🔴 Offline / Static | Basic LLM config-fix capability |
| [GSMA Open Telco](https://huggingface.co/datasets/GSMA/ot-full) | Q&A telecom knowledge | ⭐️⭐️ <br> Multiple telecom datasets | ⭐️⭐️⭐️ <br> 20,588 samples | ⭐️ <br> Simple offline validator | 🔴 Offline / Static | Basic LLM telecom knowledge |

**Notes:** `Type=Online` indicates that agents can observe, modify and interact with a live network environment while running. `Offline` benchmarks evaluate pre-collected (or generated) samples.

## 📚 Citation

If you use NIKA in your research, please cite:

```bibtex
@misc{nika25long,
  title          = {A Network Arena for Benchmarking AI Agents on Network Troubleshooting},
  author         = {Zhihao Wang and Alessandro Cornacchia and Alessio Sacco and Franco Galante and Marco Canini and Dingde Jiang},
  year           = {2025},
  eprint         = {2512.16381},
  archivePrefix  = {arXiv},
  primaryClass   = {cs.NI},
  url            = {https://arxiv.org/abs/2512.16381}
}
```

Please also cite our [NGNO '25 paper](https://doi.org/10.1145/3748496.3748990):

```bibtex
@inproceedings{nika25ngno,
  title        = {Towards a Playground to Democratize Experimentation and Benchmarking of AI Agents for Network Troubleshooting},
  author       = {Wang, Zhihao and Cornacchia, Alessandro and Galante, Franco and Centofanti, Carlo and Sacco, Alessio and Jiang, Dingde},
  year         = {2025},
  publisher    = {Association for Computing Machinery},
  url          = {https://doi.org/10.1145/3748496.3748990},
  booktitle    = {Proceedings of the 1st Workshop on Next-Generation Network Observability},
  location     = {Coimbra, Portugal},
  series       = {NGNO '25}
}
```

## 🙏 Acknowledgement

We thank the authors of [AIOpsLab](https://github.com/microsoft/AIOpsLab) for their useful feedbacks.

## 📄 License

NIKA is released under the MIT License.
