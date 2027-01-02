# NIKA documentation

[Install NIKA and run your first task](../README.md) or open the [interactive shell](operations/tui.md) with `uv run nika`.

## Run a benchmark

| Goal | Guides |
| --- | --- |
| Choose a task and run it | [Benchmark configuration](benchmarks/benchmark-configuration.md) · [Oracle solver](benchmarks/oracle-solver.md) |
| Run local tasks from Python | [Launch a batch with `nika.run`](benchmarks/benchmark-configuration.md#run-a-task-from-python) · [Get a reward for one attempt with `nika.rollout`](development/rollout-clients.md) |
| Review an investigation | [Inspect sessions](operations/session-inspect.md) · [Read the scores](benchmarks/evaluation-pipeline.md) · [Scoring rules](benchmarks/root-cause-evaluation.md) |
| Publish results | [Leaderboard submission](benchmarks/leaderboard-submission.md) · [Release versions](../VERSIONING.md) |
| Migrate or run older releases | [Migrate older configs and tasks](compat/migration.md) · [Run release 0.1.0](compat/release-0.1.0.md) |

## Use your own agent

- [Choose an agent and model](agents/agent-implementations.md), check [provider support](agents/agent-reference.md) or use a [community agent](agents/community/README.md).
- [Connect your harness](agents/custom-agents.md) or follow the [NOOA example](agents/nooa-example.md).
- Configure [tools](agents/mcp-servers.md), [skills](agents/agent-skills.md) or [sandboxes](operations/agent-sandbox.md).

## Build a task

[Choose an environment](operations/network-scenarios.md) and [find a failure](operations/failures.md). Then [define a task](development/creating-benchmark-tasks.md), [schedule events](benchmarks/scheduling.md) and [check release eligibility](benchmarks/release-admission.md).

Each environment family has its own guide: [data-center Clos](operations/scenarios/clos-datacenter.md) · [campus and enterprise](operations/scenarios/campus-enterprise.md) · [programmable SDN and P4](operations/scenarios/programmable-sdn-p4.md) · [ISP backbone and vendor routers](operations/scenarios/isp-wan-vendor.md) · [Kubernetes and AI inference](operations/scenarios/kubernetes-ai.md).

## Extend NIKA

| Goal | First steps |
| --- | --- |
| [Add a network environment](development/creating-benchmark-tasks.md#add-a-network-scenario) | Implement `NetworkEnvBase` and declare a `NetEnvSpec` in the environment’s `scenario.py`. |
| [Add a failure](development/creating-benchmark-tasks.md#add-an-injectable-failure) | Subclass `Failure`, define the root cause and implement injection and verification. |
| Build an external or built-in agent | Adapt [`investigator.py`](../sdk/python/example/investigator.py) to implement `diagnose` in [your own project](agents/custom-agents.md#agents-in-their-own-project) or [a one-file agent in NIKA](agents/custom-agents.md#one-file-agents). |

## Set up and operate NIKA

- [Installation](operations/installation.md) · [Configuration](operations/configuration.md) · [CLI reference](operations/cli-reference.md) · [Troubleshooting](operations/troubleshooting.md)
- [Router platforms](operations/multi-vendor-routers.md) · [Remote execution](operations/remote.md) · [Firecracker](operations/firecracker.md)
- [Host sizing](benchmarks/scenario_perf.md) · [Resource monitoring](operations/resource-monitoring.md)

See the [glossary](../GLOSSARY.md) or ask in [Slack](https://sands-lab.github.io/nika/community/). Contributors can start with [testing](development/testing.md) and the [specifications](../specs/README.md).
