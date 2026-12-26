"""Select the CI jobs a pull request needs from the paths it changes.

Each changed path maps to the smallest set of jobs that still runs the affected user workflow end to end. Pushes, manual runs, and changes to shared foundations run every job. A changed failure module or benchmark task selects failure checks (inject, verify, symptom, recover) for those failures only.

Local use, from the repository root:

    uv run python -m tests.ci.plan --base origin/dev

The ``classify`` step needs only the standard library, so the CI ``changes`` job finishes immediately and non-failure jobs start without waiting for ``plan-failures`` to install NIKA and resolve failure checks.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

AMD64 = "ubuntu-24.04"
ARM64 = "ubuntu-24.04-arm"

# Local images prepared by a full CI run.
FULL_IMAGES = (
    "nika/base",
    "nika/frr",
    "nika/nginx",
    "nika/onos",
    "nika/fabric-controller",
    "nika/p4",
    "nika/tc-bpf",
    "nika/skopeo",
    "nika/routinator",
    "nika/k3s",
    "nika/telemetry-collector",
)

PIPELINES = ("kathara", "containerlab")
ENGINE_TASKS = {
    "kathara": ("dc_clos", "link_detach", "m"),
    "containerlab": ("min3clos", "link_capacity_bottleneck", ""),
    "p4": ("p4_dc_gateway", "p4_tcam_entry_corruption", "s"),
    "sdn": ("sdn_l3_clos", "flow_rule_shadowing", "s"),
}

# At most this many targeted failure jobs per run; the summary lists the rest.
MAX_FAILURE_CASES = 16

_SCENARIO_JOBS: dict[str, dict[str, tuple[str, ...]]] = {
    "dc_clos": {"pipelines": ("kathara",)},
    "min3clos": {"pipelines": ("containerlab",)},
    "campus_lan": {"startup": ("campus_lan",)},
    "enterprise_branch": {"startup": ("enterprise_branch",)},
    "sdn_l3_clos": {"startup": ("sdn_l3_clos",), "engine": ("sdn",)},
    "p4_dc_fabric": {"startup": ("p4_dc_fabric",), "engine": ("p4",)},
    "p4_dc_gateway": {"startup": ("p4_dc_gateway",), "engine": ("p4",)},
    "clos": {"pipelines": ("kathara",), "startup": ("sdn_l3_clos", "p4_dc_fabric")},
}

# Shared packages can select the same startup jobs as individual scenarios.
STARTUP_SCENARIOS = tuple(
    dict.fromkeys(
        scenario
        for jobs in _SCENARIO_JOBS.values()
        for scenario in jobs.get("startup", ())
    )
)
# Start these deployments with a curated failure. The shared LAN in llm-d
# has no point-to-point link for link_flap.
_FAILURE_STARTUPS = {
    "isp": ("link_flap", "isp_abilene"),
    "k8s_lab": ("link_flap", "k8s_lab"),
    "llmd_lab": ("k8s_service_selector_mismatch", "llmd_lab"),
}
# Environments that need a licensed vendor image GitHub-hosted runners lack.
_VENDOR_SCENARIOS = ("iosxr_simple_bgp", "routeros_simple_bgp")
_DOCKERFILE_DIR = "src/nika/net_env/utils/kathara/docker_files/"
_DOCKERFILE_EXTRAS = {"onos-entrypoint.sh": "nika/onos"}
# Images built FROM another nika/* image rebuild with their parent.
_IMAGE_CHILDREN = {"nika/base": ("nika/fabric-controller", "nika/telemetry-collector")}


@dataclass
class Plan:
    unit: bool = False
    install: bool = False
    install_full: bool = False
    arm64: bool = False
    images: set[str] = field(default_factory=set)
    startup: set[str] = field(default_factory=set)
    pipelines: set[str] = field(default_factory=set)
    engine: set[str] = field(default_factory=set)
    published_engine: bool = False
    # Failure modules (repository paths) and benchmark files whose cases changed.
    failure_modules: set[str] = field(default_factory=set)
    case_files: set[str] = field(default_factory=set)
    # Targeted failure cases, filled by ``resolve``.
    failures: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)

    def request_failure(self, failure: str, scenario: str | None = None) -> None:
        """Preserve first-request order when several paths select the same check."""
        request = {"failure": failure}
        if scenario is not None:
            request["scenario"] = scenario
        if request not in self.failures:
            self.failures.append(request)

    def full(self, reason: str) -> None:
        self.unit = self.install = self.published_engine = True
        self.images.update(FULL_IMAGES)
        self.startup.update(STARTUP_SCENARIOS)
        self.pipelines.update(PIPELINES)
        self.engine.update(ENGINE_TASKS)
        self.request_failure("link_down")
        self.request_failure("link_down", "min3clos")
        self.reasons.setdefault("full", reason)

    def core_e2e(self) -> None:
        """User workflow from install through benchmark, on every backend."""
        self.unit = self.install = True
        self.pipelines.update(PIPELINES)
        self.engine.add("kathara")

    def scenario(self, name: str) -> None:
        jobs = _SCENARIO_JOBS.get(name)
        if jobs is None:
            self.unit = True
            if case := _FAILURE_STARTUPS.get(name):
                self.request_failure(*case)
            elif name in _VENDOR_SCENARIOS:
                self.notes.append(
                    f"`{name}` needs a licensed vendor image; PR CI does not start it."
                )
            else:
                self.all_scenarios()
            return
        self.unit = True
        self.pipelines.update(jobs.get("pipelines", ()))
        self.startup.update(jobs.get("startup", ()))
        self.engine.update(jobs.get("engine", ()))

    def all_scenarios(self) -> None:
        self.unit = True
        self.startup.update(STARTUP_SCENARIOS)
        self.pipelines.update(PIPELINES)


def classify(paths: list[str], *, event: str = "pull_request") -> Plan:
    """Map changed repository paths to CI jobs."""
    plan = Plan()
    if event != "pull_request":
        plan.full(f"`{event}` event")
        plan.arm64 = True
        plan.install_full = True
    for path in paths:
        _classify_path(plan, path)
    return plan


def _classify_path(plan: Plan, path: str) -> None:
    p = path
    parts = p.split("/")
    name = parts[-1]

    # Foundations every job depends on.
    if p in {
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".github/workflows/ci.yml",
    } or p.startswith(".github/actions/"):
        plan.full(f"`{p}`")
        plan.arm64 = True
        return
    # Contracts, agent instructions, and ownership rules: the static and
    # unit-contract jobs check their structure and the PR guardrails.
    if (
        p.startswith(("specs/", ".agents/skills/", ".claude/"))
        or name in {"AGENTS.md", "CLAUDE.md"}
        or p == ".github/CODEOWNERS"
    ):
        plan.unit = True
        return
    if p in {"tests/ci/plan.py", "tests/ci/constants.py", "tests/conftest.py"}:
        plan.full(f"`{p}`")
        return
    if p.startswith(("tests/support/", "config/")):
        plan.full(f"`{p}`")
        return
    if p.startswith(".github/scripts/") or (
        p.startswith("scripts/") and p.endswith(".py")
    ):
        # The offline job also lints and type-checks scripts.
        plan.unit = True
        return
    if p == "scripts/install.sh":
        plan.install = plan.install_full = plan.arm64 = True
        return
    if p == ".env.example":
        plan.install = plan.arm64 = True
        return
    if p == "scripts/download-release.sh":
        # The installer and the engine images fetch per-architecture archives.
        plan.install = plan.arm64 = plan.published_engine = True
        plan.engine.add("kathara")
        return

    if p.startswith("benchmark/releases/"):
        plan.unit = plan.published_engine = True
        plan.engine.add("kathara")
        return
    if p.startswith("benchmark/"):
        plan.unit = True
        if p.startswith("benchmark/working/") and p.endswith((".yaml", ".yml")):
            plan.case_files.add(p)
        return

    # Tests: run the job that owns the changed test.
    if p.startswith("tests/"):
        plan.unit = True
        if p == "tests/ci/test_images.py":
            plan.images.update(FULL_IMAGES)
        elif p == "tests/ci/test_scenario_startup.py":
            plan.startup.update(STARTUP_SCENARIOS)
        elif p in {
            "tests/ci/test_pipeline_smoke.py",
            "tests/nika/workflows/test_schedule_live.py",
        }:
            plan.pipelines.add("kathara")
        elif p == "tests/ci/test_benchmark_startup.py":
            plan.install = True
        elif p in {"tests/ci/test_failure_case.py", "tests/ci/failure_cases.py"}:
            plan.request_failure("link_down")
        elif p.startswith("tests/nika/workflows/integration/"):
            plan.pipelines.update(PIPELINES)
        elif p == "tests/ci/engine.py":
            plan.engine.update(ENGINE_TASKS)
        elif p == "tests/benchmark/test_engine_container_e2e.py":
            plan.engine.update(ENGINE_TASKS)
            plan.published_engine = True
        elif p.startswith("tests/benchmark/"):
            plan.install = True
        return

    if p in {
        ".github/workflows/nightly.yml",
        ".github/workflows/release-admission.yml",
        ".github/workflows/release-engine-verify.yml",
        "scripts/compile_agent_requirements.sh",
        "pyrightconfig.json",
    }:
        plan.unit = True
        return
    # Documentation and git hooks: the unit job checks doc links, spec sync,
    # and commit message rules.
    if p.startswith(("docs/", "scripts/git-hooks/")) or (
        "/" not in p and p.endswith(".md")
    ):
        plan.unit = True
        return
    if p.startswith(("sdk/", "scripts/release_admission/")):
        plan.unit = True
        return
    if not p.startswith("src/"):
        # Other workflows and helper scripts.
        return

    # nika/* images. Labs build them on demand, so a changed image also starts
    # every light lab to exercise its contents.
    if p.startswith(_DOCKERFILE_DIR) or (
        p.startswith("src/nika/net_env/") and name.startswith("Dockerfile.")
    ):
        rest = p[len(_DOCKERFILE_DIR) :]
        plan.arm64 = True
        plan.all_scenarios()
        if name.startswith("Dockerfile."):
            image = f"nika/{name.removeprefix('Dockerfile.')}"
            plan.images.update((image, *_IMAGE_CHILDREN.get(image, ())))
        elif rest.split("/")[0] in _DOCKERFILE_EXTRAS:
            plan.images.add(_DOCKERFILE_EXTRAS[rest.split("/")[0]])
        else:
            plan.images.update(FULL_IMAGES)
        return

    if p == "src/nika/workflows/setup/images.py":
        plan.install_full = True
        plan.core_e2e()
        return

    if p.startswith(
        (
            "src/nika/benchmark.py",
            "src/nika/task.py",
            "src/nika/net_env/isp/options.py",
            "src/nika/task_identity.py",
            "src/nika/incident.py",
            "src/nika/release/",
            "src/nika/workflows/benchmark/",
            "src/nika/benchmark_engine/",
            "src/nika/engine_protocol.py",
            "src/nika/firecracker/",
            "src/nika/rollout/",
        )
    ):
        if p == "src/nika/net_env/isp/options.py":
            plan.scenario("isp")
        if p.startswith("src/nika/benchmark_engine/docker/"):
            plan.arm64 = True
        plan.core_e2e()
        plan.engine.update(ENGINE_TASKS)
        plan.published_engine = True
        return
    if p.startswith("src/nika/net_env/"):
        sub = parts[3] if len(parts) > 4 else None
        if sub == "utils":
            kind = parts[4].split(".")[0] if len(parts) > 4 else None
            if kind in {"containerlab", "sonic", "nokia_srlinux"}:
                plan.unit = True
                plan.pipelines.add("containerlab")
            elif kind in {"iosxr", "routeros"}:
                plan.scenario(f"{kind}_simple_bgp")
            elif kind is not None and kind.startswith("k8s"):
                plan.scenario("k8s_lab")
            elif kind == "kathara" and parts[5:6] == ["isp"]:
                plan.scenario("isp")
            else:
                plan.all_scenarios()
        elif sub is not None:
            plan.scenario(sub)
        else:
            plan.all_scenarios()
        return

    if p.startswith("src/nika/failures/"):
        plan.unit = True
        domain = parts[3] if len(parts) > 4 else None
        if domain is None or domain in {"support", "rca"}:
            # Shared failure machinery: one representative failure per backend.
            plan.request_failure("link_down")
            plan.pipelines.update(PIPELINES)
        elif p.endswith(".py"):
            plan.failure_modules.add(p)
        return
    if p.startswith("src/nika/probes/"):
        plan.all_scenarios()
        plan.request_failure("link_down")
        return
    if p.startswith("src/nika/validation/"):
        plan.unit = True
        plan.request_failure("link_down")
        plan.pipelines.add("kathara")
        return

    if p.startswith(("src/nika/traffic/", "src/nika/telemetry/")):
        plan.unit = True
        plan.pipelines.update(PIPELINES)
        return
    if (
        p.startswith(
            (
                "src/agent/",
                "src/nika/agents/",
                "src/nika/evaluator/",
                "src/nika/metrics/",
                "src/nika/run_config/",
            )
        )
        or p == "src/nika/schedule.py"
    ):
        plan.unit = True
        plan.pipelines.add("kathara")
        return
    if p.startswith(("src/nika/audit/", "src/nika/inspect/", "src/nika/tui/")):
        plan.unit = True
        return
    if p.startswith("src/nika/topology/"):
        plan.scenario("isp")
        return
    if (
        p.startswith(
            (
                "src/nika/execution/",
                "src/nika/workflows/",
                "src/nika/cli/",
                "src/nika/runtime/",
                "src/nika/service/",
                "src/nika/mcp/",
                "src/nika/remote/",
                "src/nika/utils/",
            )
        )
        or p == "src/nika/config.py"
    ):
        plan.core_e2e()
        return
    # Unknown source paths run everything rather than miss a regression.
    plan.full(f"`{p}` has no narrower rule")


# --------------------------------------------------------------------------
# Failure case resolution (imports NIKA).
# --------------------------------------------------------------------------


def _interleave_buckets(buckets: list[list[dict]]) -> list[dict]:
    out: list[dict] = []
    index = 0
    while True:
        added = False
        for bucket in buckets:
            if index < len(bucket):
                out.append(bucket[index])
                added = True
        if not added:
            break
        index += 1
    return out


def _round_robin_tier(
    items: list[dict],
    domain_of,
    seen_domains: set[str],
    seen_scenarios: set[str],
) -> list[dict]:
    """Order cases round-robin across failure domains and scenarios."""
    if len(items) <= 1:
        for item in items:
            seen_domains.add(domain_of(item["failure"]))
            seen_scenarios.add(item["scenario"])
        return list(items)

    by_domain: dict[str, list[dict]] = defaultdict(list)
    domain_order: list[str] = []
    for item in items:
        dom = domain_of(item["failure"])
        if dom not in by_domain:
            domain_order.append(dom)
        by_domain[dom].append(item)

    # Within each domain, cycle distinct scenarios first (unseen scenarios ahead).
    domain_queues: dict[str, list[dict]] = {}
    for dom in domain_order:
        by_scen: dict[str, list[dict]] = defaultdict(list)
        scen_order: list[str] = []
        for item in by_domain[dom]:
            scen = item["scenario"]
            if scen not in by_scen:
                scen_order.append(scen)
            by_scen[scen].append(item)
        ordered_scens = sorted(
            scen_order, key=lambda s: (s in seen_scenarios, scen_order.index(s))
        )
        domain_queues[dom] = _interleave_buckets([by_scen[s] for s in ordered_scens])

    ordered_domains = sorted(
        domain_order,
        key=lambda d: (
            d in seen_domains,
            all(item["scenario"] in seen_scenarios for item in domain_queues[d]),
            domain_order.index(d),
        ),
    )
    balanced = _interleave_buckets([domain_queues[d] for d in ordered_domains])
    for item in balanced:
        seen_domains.add(domain_of(item["failure"]))
        seen_scenarios.add(item["scenario"])
    return balanced


def _variant_group_key(case: dict) -> tuple:
    return (
        case["id"],
        case.get("topo_size", ""),
        json.dumps(case.get("deploy_options"), sort_keys=True),
        tuple(case.get("env_run_args") or ()),
    )


def resolve(plan: Plan, *, base: str | None, repo: Path) -> Plan:
    """Turn failure modules and changed benchmark rows into targeted cases."""
    if not (plan.failures or plan.failure_modules or plan.case_files):
        return plan
    from nika.incident import HEALTHY_FAILURE
    from tests.ci.failure_cases import (
        case_failures,
        changed_case_rows,
        failure_domain,
        failures_in_module,
        failures_in_package,
        select_failure_case,
    )

    changed: list[dict] = []
    for path in sorted(plan.case_files):
        if base is None:
            continue
        for row in changed_case_rows(path, base=base, repo=repo):
            scenario = str(row.get("scenario"))
            try:
                failures = case_failures(row)
            except (KeyError, ValueError) as error:
                plan.notes.append(f"A changed task in `{path}` is invalid: {error}")
                continue
            inject = row.get("inject") if len(failures) == 1 else None
            changed.extend(
                {
                    "failure": failure,
                    "scenario": scenario,
                    "inject": inject,
                    "topo_size": row.get("topo_size"),
                    "device_profile": row.get("device_profile"),
                    "backend": row.get("backend"),
                }
                for failure in failures
                if failure != HEALTHY_FAILURE
            )

    explicit_requests = list(plan.failures)
    module_requests: list[dict] = []
    helpers: list[str] = []
    for module in sorted(plan.failure_modules):
        names = failures_in_module(module)
        if names:
            module_requests.extend({"failure": name} for name in names)
        else:
            helpers.append(module)
    helper_requests = [
        {"failure": n} for module in helpers for n in failures_in_package(module)
    ]

    selected_ids: set[str] = set()

    # Tier 0: changed benchmark rows, grouping multiple inject variants of the
    # same deployment onto a single matrix entry.
    grouped_changed: dict[tuple, dict] = {}
    grouped_variants: dict[tuple, list[dict]] = {}
    for request in changed:
        case = select_failure_case(**request)
        if case is None:
            plan.notes.append(
                f"`{request['failure']}` has no case that GitHub-hosted runners "
                "can start, such as one without a licensed vendor image; "
                "PR CI does not run it."
            )
            continue
        gkey = _variant_group_key(case)
        inject = case.get("inject_params")
        if gkey not in grouped_changed:
            grouped_changed[gkey] = dict(case)
            grouped_variants[gkey] = [inject] if inject is not None else []
            selected_ids.add(case["id"])
        elif inject is not None and inject not in grouped_variants[gkey]:
            grouped_variants[gkey].append(inject)
    tier0: list[dict] = []
    for gkey, entry in grouped_changed.items():
        variants = grouped_variants[gkey]
        if len(variants) > 1:
            entry["inject_variants"] = variants
        elif variants:
            entry["inject_params"] = variants[0]
        tier0.append(entry)

    # Tiers 1..3: explicit requests, changed failure modules, helper packages.
    other_tiers: list[list[dict]] = []
    for tier_requests in (explicit_requests, module_requests, helper_requests):
        tier_cases: list[dict] = []
        for request in tier_requests:
            case = select_failure_case(**request)
            if case is None:
                plan.notes.append(
                    f"`{request['failure']}` has no case that GitHub-hosted runners "
                    "can start, such as one without a licensed vendor image; "
                    "PR CI does not run it."
                )
                continue
            if case["id"] not in selected_ids:
                selected_ids.add(case["id"])
                tier_cases.append(case)
        other_tiers.append(tier_cases)

    seen_domains: set[str] = set()
    seen_scenarios: set[str] = set()
    selected: list[dict] = []
    for tier in (tier0, *other_tiers):
        selected.extend(
            _round_robin_tier(tier, failure_domain, seen_domains, seen_scenarios)
        )

    if len(selected) > MAX_FAILURE_CASES:
        skipped = ", ".join(f"`{c['id']}`" for c in selected[MAX_FAILURE_CASES:])
        plan.notes.append(
            f"Not run because of the {MAX_FAILURE_CASES}-case limit: {skipped}."
        )
        selected = selected[:MAX_FAILURE_CASES]
    plan.failures = selected
    plan.unit = plan.unit or bool(selected)
    return plan


# --------------------------------------------------------------------------
# Output.
# --------------------------------------------------------------------------


def outputs(plan: Plan) -> dict[str, str]:
    """GitHub Actions outputs: booleans and JSON matrices."""
    oses = [AMD64, ARM64] if plan.arm64 else [AMD64]
    engine_jobs = []
    engine_os = []
    for os_name in oses:
        for runtime in sorted(plan.engine):
            if runtime == "sdn" and os_name == ARM64:
                continue  # ONOS is emulated on arm64.
            # Verify the published 0.1.0 topology once per architecture.
            topology = os_name not in engine_os
            if topology:
                engine_os.append(os_name)
            engine_jobs.append(dict(os=os_name, runtime=runtime, topology=topology))

    def flag(value: bool) -> str:
        return "true" if value else "false"

    return {
        "unit": flag(plan.unit),
        "install": flag(plan.install),
        "install_full": flag(plan.install_full),
        "os": json.dumps(oses),
        "images": json.dumps(sorted(plan.images)),
        "has_images": flag(bool(plan.images)),
        "startup": json.dumps(sorted(plan.startup)),
        "has_startup": flag(bool(plan.startup)),
        "pipeline_kathara": flag("kathara" in plan.pipelines),
        "pipeline_containerlab": flag("containerlab" in plan.pipelines),
        "engine": json.dumps({"include": engine_jobs}),
        "engine_os": json.dumps(engine_os),
        "has_engine": flag(bool(plan.engine)),
        "published_engine": flag(plan.published_engine),
        "failures": json.dumps({"include": plan.failures}),
        "has_failures": flag(bool(plan.failures)),
    }


def summary(plan: Plan, paths: list[str]) -> str:
    out = outputs(plan)
    lines = ["### CI plan", ""]
    if "full" in plan.reasons:
        lines.append(f"Full run: {plan.reasons['full']}.")
    lines.append(f"Architectures: {', '.join(json.loads(out['os']))}")
    failure_labels = [str(c.get("id") or c.get("failure") or "") for c in plan.failures]
    rows = [
        ("unit + contract", plan.unit),
        ("install to benchmark", plan.install),
        ("images", ", ".join(sorted(plan.images))),
        ("light startup", ", ".join(sorted(plan.startup))),
        ("mock-agent pipeline", ", ".join(sorted(plan.pipelines))),
        ("current engine", ", ".join(sorted(plan.engine))),
        ("published engines", plan.published_engine),
        ("failure checks", ", ".join(label for label in failure_labels if label)),
    ]
    lines += ["", "| Job | Selected |", "| --- | --- |"]
    for name, value in rows:
        shown = value if isinstance(value, str) else ("yes" if value else "")
        lines.append(f"| {name} | {shown or '-'} |")
    if plan.notes:
        lines += ["", *(f"- {note}" for note in dict.fromkeys(plan.notes))]
    lines += ["", f"<details><summary>{len(paths)} changed paths</summary>", ""]
    lines += [f"- `{p}`" for p in paths[:200]]
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _git_changed(merge_base: str, repo: Path) -> list[str]:
    """Paths changed since ``merge_base``, including uncommitted and new files."""
    diff = _git(repo, "diff", "--name-only", merge_base)
    new = _git(repo, "ls-files", "--others", "--exclude-standard")
    return sorted({line for line in (diff + new).splitlines() if line})


def removed_images(paths: list[str], repo: Path) -> set[str]:
    """Images whose Dockerfile the change deletes; the image job has nothing to build."""
    return {
        f"nika/{Path(p).name.removeprefix('Dockerfile.')}"
        for p in paths
        if Path(p).name.startswith("Dockerfile.") and not (repo / p).exists()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument(
        "step", nargs="?", choices=("classify", "resolve", "all"), default="all"
    )
    parser.add_argument("--event", default="pull_request")
    parser.add_argument(
        "--base", help="Base revision; also lists changed paths when --files is absent."
    )
    parser.add_argument(
        "--files", type=Path, help="File with one changed path per line."
    )
    parser.add_argument(
        "--state", type=Path, help="Plan state passed from classify to resolve."
    )
    args = parser.parse_args(argv)
    repo = Path(__file__).resolve().parents[2]

    if args.step == "resolve":
        assert args.state is not None, "--state is required for resolve"
        state = json.loads(args.state.read_text())
        paths = state.pop("paths")
        defaults = Plan()
        for key, value in state.items():
            if isinstance(getattr(defaults, key), set):
                state[key] = set(value)
        plan = Plan(**state)
    else:
        if args.files is not None:
            paths = [
                line.strip()
                for line in args.files.read_text().splitlines()
                if line.strip()
            ]
        elif args.base:
            args.base = _git(repo, "merge-base", args.base, "HEAD").strip()
            paths = _git_changed(args.base, repo)
        else:
            paths = []
        plan = classify(paths, event=args.event)
        plan.images -= removed_images(paths, repo)

    if args.step == "classify":
        assert args.state is not None, "--state is required for classify"
        needs = bool(plan.failure_modules or plan.case_files or plan.failures)
        if needs:
            plan.unit = True
        state = asdict(plan)
        state = {k: sorted(v) if isinstance(v, set) else v for k, v in state.items()}
        args.state.write_text(json.dumps({**state, "paths": paths}))
        classify_outputs = outputs(plan)
        classify_outputs["failures"] = json.dumps({"include": []})
        classify_outputs["has_failures"] = "false"
        classify_outputs["needs_resolve"] = "true" if needs else "false"
        classify_outputs["needs_base"] = "true" if plan.case_files else "false"
        _emit(classify_outputs)
        if not needs:
            step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if step_summary:
                with open(step_summary, "a", encoding="utf-8") as fh:
                    fh.write(summary(plan, paths))
        return 0

    plan = resolve(plan, base=args.base, repo=repo)
    _emit(outputs(plan))
    text = summary(plan, paths)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    if not os.environ.get("GITHUB_OUTPUT"):
        print(text)
    return 0


def _emit(values: dict[str, str]) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(f"{k}={v}\n" for k, v in values.items())
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        sys.stdout.write(lines)


if __name__ == "__main__":
    raise SystemExit(main())
