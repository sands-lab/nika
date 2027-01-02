# Glossary

Terms used across NIKA's documentation. Pick the term that matches what the reader is doing; when two terms overlap, the definitions below say how they relate.

A NIKA benchmark is a set of **tasks**. Each task specifies how to reproduce a network incident and what the agent must diagnose.

## Benchmarks

| Term | Meaning |
| --- | --- |
| **Task** | An incident specification and a diagnosis objective. Use the task ID from `nika case browse` to select a preset. The shorter task label (for example, `dc_clos_s_link_down`) selects defaults for `nika agent run --problem`. Code, configuration files, and some commands call it a *case* (`cases:`, `nika case browse`). Prefer “task” in prose. |
| **Incident specification** | The network scenario, set of faults and traffic workload that reproduce an incident. A healthy control has an empty fault set. |
| **Diagnosis objective** | What the agent must determine, such as whether a fault exists, which resources are affected or what the root causes are. |
| **Network environment** | A network design NIKA can deploy and run, such as the data center Clos `dc_clos`, on Kathará or Containerlab. Code and CLI options call the design a *scenario* (`scenario:`, `nika env run`), and older documentation calls the running deployment a *lab*. Prefer “environment”; “scenario” is an acceptable alternative. |
| **Device profile** | The router platform an environment deploys: `frr`, `nokia_srlinux`, `sonic`, `iosxr`, or `routeros`. Pass it as `--device-profile`; tasks store it as `device_profile`. Containerlab environments run Nokia SR Linux by default and SONiC with `--device-profile sonic`; see [SONiC routers on Containerlab](docs/operations/scenarios/isp-wan-vendor.md#sonic-routers-on-containerlab). |
| **Vendor twin** | An optional release task that reruns a core task's incident on another router platform, such as IOS XR, RouterOS, SR Linux, or SONiC, for cross-vendor comparison. A release run skips vendor twins unless you select them with `--task-id`. |
| **Network incident** | The network disruption the agent investigates, caused by one or more injected failures. A healthy task has no failure and checks that the agent does not report one. |
| **Network traffic pattern** | The traffic that flows through the environment while the incident is live, such as service requests, SNDlib demand replay on an ISP backbone, or synchronized bursts toward one receiver. Every environment runs its business traffic; a task can add a background traffic profile with `traffic:`. Some failures start traffic of their own. |
| **Telemetry** | Optional per-task monitoring data that devices in the environment export to a collector the agent can query: flow records (NetFlow, IPFIX, or sFlow), device metrics (Prometheus), endpoint reachability probes (PingMesh), and syslog. A task enables it with `telemetry:`; see [telemetry](docs/operations/network-scenarios.md#telemetry). |
| <a name="int-md"></a>**INT-MD** | In-band Network Telemetry in embedded-data mode. Each switch on a monitored packet’s path adds its hop metadata to the packet; the last switch removes the metadata and reports the whole path as one packet trace. |
| <a name="int-mx"></a>**INT-MX** | In-band Network Telemetry in export mode, used by the engine of benchmark release `0.2.0`. Each switch on a monitored packet’s path exports its own hop report, and the collector groups reports with the same flow and packet identifiers into a packet trace. |
| **Trial** | One scored run of a task. A task can be repeated across multiple trials. |
| **Benchmark release** | A published version of the benchmark tasks, such as `0.2.0`, split into Dev and Test sets. Published releases do not change; the [versioning policy](VERSIONING.md) defines how versions are numbered. |
| **Release admission** | The [checks on candidate tasks](docs/benchmarks/release-admission.md) before a benchmark release is frozen. NIKA verifies the configurations and live behavior of the Dev and Test tasks and records the results in an admission receipt. |
| **Admission receipt** | The `admission.json` file that records, for every Dev and Test task of a candidate release, its admission verdict and checks, with the commit and image IDs they ran on. `nika benchmark freeze` validates it before it creates the release. |
| **Benchmark engine** | The code of one benchmark release that deploys its environments, injects its failures, serves its MCP tools through its MCP gateway, and scores answers, selected by the release manifest's Git reference (tag or commit). The current NIKA CLI drives it through the [benchmark release contracts](specs/benchmark-contracts.md). It runs environments on an emulation backend such as Kathará or Containerlab. |
| **Benchmark revision** | The first two components of a release version, such as `1.0` in `1.0.3`. It identifies the tasks and evaluation that results were scored against, and the leaderboard shows it. |

## Runs

| Term | Meaning |
| --- | --- |
| **Failure** (fault) | A root cause NIKA injects into a scenario, such as `link_down`. A failure definition specifies its targets, parameters and observable effects. |
| **Failure check** | A CI test that injects one failure into one environment and verifies the fault, its symptoms, and recovery, without an agent. See [Rerun a CI failure check](docs/development/testing.md#rerun-a-ci-failure-check). |
| **Session** | One deployed environment with its injected failures and results directory, from deployment until it is closed. |
| **Schedule** | A task's timeline for failure injection, recovery, traffic activation, and agent startup. Each session measures offsets from its own ready time; see [Incident scheduling](docs/benchmarks/scheduling.md). |
| **Diagnosis** | The run phase in which the agent investigates the environment and writes a free-text report. |
| **Submission** | The run phase in which the agent turns its frozen report into a structured answer: the failed resources and fault types. |
| **Ground truth** | The failures NIKA actually injected, which the submission is scored against. |
| **Oracle solver** | The `oracle` agent. It knows the ground truth and submits it only after the failure's playbook confirms the fault through the agent's MCP tools. See [Oracle solver](docs/benchmarks/oracle-solver.md). |
| **Playbook** | A failure's reference diagnosis: the MCP tool calls an operator would make, the observation each must show, and which observations are evidence for the root cause. |
| **Leaderboard submission** | One result package submitted to the leaderboard: the scores of one agent and model on a benchmark release, with its trajectories. Not the *Submission* run phase. |
| **Submission audit** | A [review of a leaderboard submission](.agents/skills/nika-submission-audit/SKILL.md) after the trials finish. Reviewers use trajectories and scores to identify audit issues. |
| **Audit issue** | A confirmed defect in the benchmark, its harness, or the runs of a leaderboard submission, such as a shortcut or a tool that always fails. Reviewers record these issues separately from the failures NIKA injects. |

## Agents

| Term | Meaning |
| --- | --- |
| **Agent** | What NIKA evaluates: a **model** plus the **harness** that drives it. Developers connect, run, and compare agents. |
| **Model** | The LLM that reasons, such as `gpt-5-mini` or `Qwen3.6-35B-A3B`, reached through an LLM **provider**. |
| **Harness** | The code around the model: the investigation loop, prompts, tool access, and step limits. It can be a thin wrapper or a full framework such as LangGraph or Claude Code. Use it when the code around the model is the subject, for example when comparing harnesses with the same model. |
| **Provider** | Where NIKA sends model requests: `openai`, `anthropic`, `deepseek`, or `custom` for a self-hosted endpoint. |
| **MCP tools** | The tools an agent uses to inspect the environment, such as running commands on devices or a Pingmesh snapshot. NIKA serves them through the MCP gateway. |
| <a id="step"></a> **Step** | A model generation request the sandbox model proxy records as completed, including sub-agent generation and context compaction. Token counting, model listing, and failed requests are not steps. See [Step limit](docs/agents/agent-reference.md#step-limit). |

## Rollout

A rollout is one complete task attempt executed through NIKA’s benchmark lifecycle. An external client supplies a task and agent configuration; NIKA returns the native outcome, terminal reward when available, and artifact paths. See [external rollout clients](docs/development/rollout-clients.md).
