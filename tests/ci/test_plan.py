"""Path-to-job rules of the CI planner."""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from importlib import import_module
from itertools import combinations
from pathlib import Path

import pytest
import yaml

from tests.ci.plan import (
    _FAILURE_STARTUPS,
    _SCENARIO_JOBS,
    _VENDOR_SCENARIOS,
    AMD64,
    ARM64,
    ENGINE_TASKS,
    STARTUP_SCENARIOS,
    Plan,
    classify,
    main,
    outputs,
    resolve,
)

pytestmark = pytest.mark.unit


def test_all_python_scripts_trigger_offline_checks():
    paths = subprocess.check_output(
        ["git", "ls-files", "scripts/*.py"],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
    ).splitlines()
    assert paths
    assert not [path for path in paths if not classify([path]).unit]


def _images(out: dict[str, str]) -> set[str]:
    return set(json.loads(out["images"]))


_JOB_FLAGS = (
    "install",
    "has_images",
    "has_startup",
    "pipeline_kathara",
    "pipeline_containerlab",
    "has_engine",
    "published_engine",
    "has_failures",
)


def _jobs(*paths: str, event: str = "pull_request") -> dict[str, str]:
    return outputs(classify(list(paths), event=event))


def _init_git_repo(repo: Path) -> None:
    for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "base")):
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
        )


def test_docs_run_only_unit_job() -> None:
    # The unit job checks doc links, spec sync, and commit message rules.
    for path in ("docs/README.md", "README.md", "scripts/git-hooks/commit-msg"):
        out = _jobs(path)
        assert out["unit"] == "true", path
        assert out["has_images"] == "false", path
        assert out["has_engine"] == "false", path
        assert out["pipeline_kathara"] == "false", path
    assert _jobs(".github/workflows/claude-issue-triage.yml")["unit"] == "false"


def test_offline_contract_inputs_select_only_unit_job() -> None:
    for path in (
        ".github/workflows/nightly.yml",
        ".github/workflows/release-admission.yml",
        ".github/workflows/release-engine-verify.yml",
        "VERSIONING.md",
        "docs/agents/agent-reference.md",
        "docs/benchmarks/leaderboard-submission.md",
        "docs/development/creating-benchmark-tasks.md",
        "docs/operations/configuration.md",
        "scripts/compile_agent_requirements.sh",
        ".github/scripts/dev_nightly.py",
        "scripts/release_admission/matrix.py",
        "specs/failure-sources.json",
        "specs/failure-reference.md",
        "specs/generated/coverage-matrix.md",
        "scripts/render_coverage_matrix.py",
        "scripts/failure_sources.py",
        "scripts/generate_p4_stubs.py",
        "pyrightconfig.json",
        "docs/operations/failures.md",
    ):
        out = _jobs(path)
        assert out["unit"] == "true", path
        assert all(out[flag] == "false" for flag in _JOB_FLAGS), path


@pytest.mark.parametrize(
    "path",
    (
        "specs/README.md",
        "specs/contracts/failure-taxonomy.yaml",
        "specs/generated/failures/link_down.md",
        "specs/proposals/new-failure.md",
        "AGENTS.md",
        "CLAUDE.md",
        "src/nika/failures/AGENTS.md",
        "tests/CLAUDE.md",
        ".agents/skills/nika-docs/SKILL.md",
        ".claude/settings.json",
        ".github/CODEOWNERS",
    ),
)
def test_contracts_and_agent_instructions_run_static_checks(path: str) -> None:
    out = _jobs(path)
    assert out["unit"] == "true", path
    assert all(out[flag] == "false" for flag in _JOB_FLAGS), path


def test_push_runs_everything_on_both_arches() -> None:
    from nika.net_env.utils.kathara.docker_files.docker_images import image_repository
    from tests.ci.constants import CI_NIKA_IMAGES

    plan = classify([], event="push")
    out = outputs(plan)
    assert json.loads(out["os"]) == ["ubuntu-24.04", ARM64]
    assert _images(out) == {image_repository(ref) for ref in CI_NIKA_IMAGES}
    assert plan.install and plan.published_engine
    assert {f.get("scenario") for f in plan.failures} == {None, "min3clos"}


def test_failure_module_selects_only_that_module() -> None:
    plan = classify(["src/nika/failures/link_interface/link.py"])
    assert plan.failure_modules == {"src/nika/failures/link_interface/link.py"}
    assert not plan.install and not plan.engine and not plan.startup
    assert json.loads(outputs(plan)["os"]) == ["ubuntu-24.04"]


def test_scenario_change_starts_that_scenario() -> None:
    plan = classify(["src/nika/net_env/campus_lan/lab.py"])
    assert plan.startup == {"campus_lan"}
    assert not plan.pipelines
    assert classify(["src/nika/net_env/dc_clos/lab.py"]).pipelines == {"kathara"}


def test_every_scenario_package_has_an_explicit_startup_route() -> None:
    from nika.net_env.net_env_pool import list_all_net_envs
    from tests.ci.failure_cases import case_from_dict
    from tests.support.failure_catalog import FAILURE_CASES

    specs = list_all_net_envs()
    for name in STARTUP_SCENARIOS:
        assert "kathara" in specs[name].supported_backends, name

    repo = Path(__file__).resolve().parents[2]
    root = repo / "src/nika/net_env"
    for declaration in root.glob("*/scenario.py"):
        package = declaration.parent.name
        module = import_module(f"nika.net_env.{package}.scenario")
        names = {
            spec.lab_name for spec in module.SCENARIOS if not spec.benchmark_excluded
        }
        plan = classify([f"src/nika/net_env/{package}/scenario.py"])
        if package in _VENDOR_SCENARIOS:
            assert plan.notes and all(spec.licensed_images for spec in module.SCENARIOS)
        elif package in _FAILURE_STARTUPS:
            resolve(plan, base=None, repo=repo)
            (case,) = plan.failures
            assert case["scenario"] in names
            assert case_from_dict(case) in FAILURE_CASES
        elif names:
            # The shared-code fallback runs existing jobs even for an unknown package.
            assert package in _SCENARIO_JOBS, f"Declare a CI route for {package}"
            started = plan.startup | {ENGINE_TASKS[job][0] for job in plan.pipelines}
            assert names <= started, (package, names - started)


def test_dockerfile_builds_image_and_starts_labs_on_both_arches() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/docker_files/Dockerfile.frr"])
    assert plan.images == {"nika/frr"}
    assert plan.arm64 and plan.startup and plan.pipelines


def _classify_files(tmp_path, monkeypatch, paths, *, needs_base: bool):
    changed = tmp_path / "changed.txt"
    changed.write_text("\n".join(paths))
    state = tmp_path / "plan.json"
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    main(["classify", "--files", str(changed), "--state", str(state)])
    assert f"needs_base={str(needs_base).lower()}" in output.read_text().splitlines()
    return json.loads(state.read_text())


def test_deleted_dockerfile_builds_no_image(tmp_path, monkeypatch) -> None:
    docker_files = "src/nika/net_env/utils/kathara/docker_files/"
    plan = _classify_files(
        tmp_path,
        monkeypatch,
        [f"{docker_files}Dockerfile.frr", f"{docker_files}Dockerfile.removed"],
        needs_base=False,
    )
    assert plan["images"] == ["nika/frr"]
    assert plan["startup"]


def test_base_image_rebuilds_its_children() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/docker_files/Dockerfile.base"])
    assert {
        "nika/base",
        "nika/fabric-controller",
        "nika/telemetry-collector",
    } <= plan.images


def test_routinator_dockerfile_builds_routinator() -> None:
    plan = classify(["src/nika/net_env/isp/rpki/Dockerfile.routinator"])
    assert "nika/routinator" in plan.images


def test_per_architecture_downloads_run_on_both() -> None:
    plan = classify(["scripts/download-release.sh"])
    assert plan.install and plan.arm64 and plan.published_engine
    assert classify(["src/nika/benchmark_engine/docker/Dockerfile"]).arm64


def test_setup_action_runs_everything() -> None:
    plan = classify([".github/actions/nika-setup/action.yml"])
    assert plan.install and plan.arm64 and plan.engine
    combined = classify(
        [
            ".github/actions/nika-setup/action.yml",
            ".github/workflows/ci.yml",
            "src/nika/probes/example.py",
        ]
    )
    assert combined.failures == plan.failures


def test_benchmark_case_files_select_changed_rows(tmp_path, monkeypatch) -> None:
    plan = _classify_files(
        tmp_path,
        monkeypatch,
        [
            "benchmark/working/cases.yaml",
            "benchmark/working/pool/dc_clos/link_down.yaml",
            "benchmark/releases/0.2.0/README.md",
        ],
        needs_base=True,
    )
    assert set(plan["case_files"]) == {
        "benchmark/working/cases.yaml",
        "benchmark/working/pool/dc_clos/link_down.yaml",
    }


def test_changed_multi_failure_and_healthy_rows_resolve(tmp_path: Path) -> None:
    cases = tmp_path / "benchmark/working/cases.yaml"
    cases.parent.mkdir(parents=True)
    cases.write_text(
        "cases:\n"
        "- {scenario: dc_clos, topo_size: s, problems: [link_flap, link_detach]}\n"
    )
    _init_git_repo(tmp_path)
    cases.write_text(
        "cases:\n"
        "- {scenario: dc_clos, topo_size: s, failures: [link_flap, link_detach]}\n"
        "- {scenario: dc_clos, topo_size: s, failures: [link_down, bgp_acl_block]}\n"
        "- {scenario: dc_clos, topo_size: s, failure: healthy, inject: {}}\n"
    )
    plan = classify(["benchmark/working/cases.yaml"])
    resolve(plan, base="HEAD", repo=tmp_path)
    assert {c["id"] for c in plan.failures} == {
        "link_down@dc_clos",
        "bgp_acl_block@dc_clos",
    }


def test_core_workflow_runs_user_e2e() -> None:
    for path in ("src/nika/execution/fault_inject.py", "src/nika/workflows/case.py"):
        plan = classify([path])
        assert plan.install
        assert plan.pipelines == {"kathara", "containerlab"}
        assert plan.engine == {"kathara"}


def test_python_entry_points_run_the_same_checks_as_the_batch_runner() -> None:
    runner = _jobs("src/nika/workflows/benchmark/run.py")
    assert runner["published_engine"] == runner["unit"] == "true"
    for filename in ("benchmark.py", "task.py", "task_identity.py", "incident.py"):
        assert _jobs(f"src/nika/{filename}") == runner
    isp = classify(["src/nika/net_env/isp/options.py"])
    assert (
        isp.published_engine
        and {"failure": "link_flap", "scenario": "isp_abilene"} in isp.failures
    )


def test_sdn_only_engine_builds_on_amd64() -> None:
    out = _jobs(
        "src/nika/net_env/sdn_l3_clos/lab.py",
        "src/nika/net_env/utils/kathara/docker_files/Dockerfile.onos",
    )
    assert [job["runtime"] for job in json.loads(out["engine"])["include"]] == ["sdn"]
    assert json.loads(out["engine_os"]) == ["ubuntu-24.04"]


def test_engine_matrix_preserves_each_runtime_and_one_topology_run_per_arch(
    monkeypatch, tmp_path
) -> None:
    from nika.config import BENCHMARK_DIR
    from nika.release.catalog import (
        load_release,
        verify_local_release_tasks,
    )
    from nika.release.load_config import load_benchmark_input
    from nika.task_identity import task_id_for_row
    from tests.benchmark.test_engine_container_e2e import _fixed_checks
    from tests.ci.engine import freeze_engine_tasks

    monkeypatch.delenv("NIKA_CI_ENGINE_SHARD_COUNT", raising=False)
    monkeypatch.delenv("NIKA_CI_ENGINE_SHARD_INDEX", raising=False)
    runtimes = {
        "kathara": ("dc_clos", "link_detach", "m"),
        "containerlab": ("min3clos", "link_capacity_bottleneck", None),
        "p4": ("p4_dc_gateway", "p4_tcam_entry_corruption", "s"),
        "sdn": ("sdn_l3_clos", "flow_rule_shadowing", "s"),
    }
    tasks = freeze_engine_tasks(tmp_path, "0123456789ab")
    release = load_release(str(tmp_path / "ci-working"), split="dev")
    assert (
        release.manifest["engine"]["image"] == "nika/benchmark-engine:ci-0123456789ab"
    )
    assert verify_local_release_tasks(release) == {v[0] for v in runtimes.values()}
    by_id = {
        task_id_for_row(row): (row["scenario"], row["failure"], row.get("topo_size"))
        for row in release.cases
    }
    assert release.case_count == len(by_id) == len(runtimes) + 1
    assert by_id[tasks["sdn_rest"]] == ("sdn_l3_clos", "healthy", "s")
    nightly = tmp_path / "nightly"
    nightly.mkdir()
    assert freeze_engine_tasks(nightly, "0123456789ab", every_failure=True) == tasks
    release = load_release(str(nightly / "ci-working"), split="dev")
    assert by_id.keys() <= {task_id_for_row(row) for row in release.cases}
    working = load_benchmark_input(BENCHMARK_DIR / "working/cases.yaml")
    assert {row["failure"] for row in release.cases} == {
        row["failure"] for row in working
    }
    assert all(row.get("topo_size") != "l" for row in release.cases)
    assert classify([], event="push").engine == set(runtimes)
    for path, published in (
        ("tests/ci/engine.py", False),
        ("tests/benchmark/test_engine_container_e2e.py", True),
    ):
        assert classify([path]) == Plan(
            unit=True, engine=set(runtimes), published_engine=published
        )
    for size in range(1, len(runtimes) + 1):
        for selected in combinations(runtimes, size):
            for arches in ([AMD64], [AMD64, ARM64]):
                out = outputs(Plan(engine=set(selected), arm64=ARM64 in arches))
                jobs = json.loads(out["engine"])["include"]
                expected = {
                    (arch, runtime)
                    for arch in arches
                    for runtime in selected
                    if (arch, runtime) != (ARM64, "sdn")
                }
                assert Counter((j["os"], j["runtime"]) for j in jobs) == Counter(
                    expected
                )
                builds = {arch for arch, _ in expected}
                assert Counter(json.loads(out["engine_os"])) == Counter(builds)
                assert Counter(j["os"] for j in jobs if j["topology"]) == Counter(
                    builds
                )
                for job in jobs:
                    task = tasks[job["runtime"]]
                    assert by_id[task] == runtimes[job["runtime"]]
                    monkeypatch.setenv("NIKA_CI_ENGINE_TASK_ID", task)
                    assert ("sdn_rest" in _fixed_checks()) == (job["runtime"] == "sdn")


@pytest.mark.parametrize("release", ["0.1.0", "0.2.0"])
def test_engine_shards_preserve_tasks_and_run_fixed_checks_once(monkeypatch, release):
    from nika.release.catalog import load_release
    from nika.workflows.benchmark.run_settings import pinned_release_tasks
    from tests.benchmark import test_engine_container_e2e as checks
    from tests.benchmark.trial_helpers import published_engine

    path = Path(__file__).parents[1] / "fixtures/benchmark/release_tasks.json"
    published = json.loads(path.read_text())
    release_tasks = [
        (split, task["task_id"])
        for split in ("dev", "test")
        for task in published[f"{release}/{split}"]
    ]
    catalogs = {}
    for split in ("dev", "test"):
        manifest = load_release(release, split=split)
        with published_engine(manifest):
            catalogs[split] = pinned_release_tasks(manifest)
    monkeypatch.setattr(checks, "pinned_release_tasks", lambda r: catalogs[r.split])
    monkeypatch.setenv("NIKA_CI_ENGINE_RELEASE", release)
    monkeypatch.setenv("NIKA_CI_ENGINE_SPLIT", "test,dev")
    monkeypatch.setenv("NIKA_CI_ENGINE_TASK_ID", "sample")
    (sample,) = checks._engine_cases()
    split, task = sample.values
    assert (split, task.task_id) in release_tasks
    assert split == "test"
    assert task.resource_class == "light" and set(task.faults) - {"healthy"}
    monkeypatch.setenv("NIKA_CI_ENGINE_SPLIT", "test")
    monkeypatch.setenv("NIKA_CI_ENGINE_TASK_ID", "light")
    (light,) = checks._engine_cases()
    assert light.values[1].task_id == min(
        t.task_id
        for t in catalogs["test"].tasks
        if t.resource_class == "light" and set(t.faults) - {"healthy"}
    )
    monkeypatch.setenv("NIKA_CI_ENGINE_SPLIT", "dev,test")
    monkeypatch.setenv("NIKA_CI_ENGINE_TASK_ID", "all")
    order = {task: index for index, task in enumerate(release_tasks)}
    for count in (1, 8, 16):
        plan = checks.release_plan(release, count)
        monkeypatch.setenv("NIKA_CI_ENGINE_SHARD_COUNT", str(count))
        assigned = []
        fixed = []
        loads = []
        for index in range(count):
            monkeypatch.setenv("NIKA_CI_ENGINE_SHARD_INDEX", str(index))
            shard = [case.values for case in checks._engine_cases()]
            ids = [(split, task.task_id) for split, task in shard]
            assert plan[index] == [f"{split}-{task}" for split, task in ids]
            assert ids and ids == sorted(ids, key=order.__getitem__)
            assigned.extend(ids)
            fixed.extend(checks._fixed_checks())
            groups = Counter()
            for _, task in shard:
                groups[task.resource_class] += 1
                groups[task.resource_class, task.scenario] += 1
            loads.append(groups)
        for group in set().union(*loads):
            sizes = [load[group] for load in loads]
            assert max(sizes) - min(sizes) <= 1, (group, sizes)
        assert Counter(assigned) == Counter(release_tasks)
        if ("test", checks.TOPOLOGY_TASK) in assigned:
            fixed.append("topology")
        assert Counter(fixed) == {"topology": 1, "sdn_rest": 1}


def test_audit_skill_scripts_run_unit_tests() -> None:
    plan = classify([".agents/skills/nika-submission-audit/scripts/audit.py"])
    assert plan.unit and not plan.install


def test_sdk_changes_run_packaging_checks() -> None:
    for path in (
        "sdk/python/pyproject.toml",
        "sdk/python/schemas/task.schema.json",
        "src/agent/base.py",
    ):
        assert _jobs(path)["unit"] == "true", path


def test_unknown_source_path_runs_everything() -> None:
    plan = classify(["src/nika/brand_new/module.py"])
    assert plan.install and plan.engine and plan.startup


def test_each_explicit_ci_test_selects_its_tier():
    workflow = Path(__file__).parents[2] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    checked = set()
    for name, job in jobs.items():
        commands = yaml.safe_dump(job, width=1_000_000)
        files = set(re.findall(r"\btests/[\w/]+\.py\b", commands))
        files.update(
            module.replace(".", "/") + ".py"
            for module in re.findall(r"-m\s+(tests\.[\w.]+)", commands)
        )
        for path in sorted(files - {"tests/ci/plan.py"}):
            flags = _jobs(path)
            expected = ("unit",) if name == "unit-contract" else _JOB_FLAGS
            assert any(flags[key] == "true" for key in expected), (name, path)
            checked.add(expected)
    assert checked == {("unit",), _JOB_FLAGS}


def test_changed_task_file_referenced_by_a_matrix_resolves(tmp_path: Path) -> None:
    from tests.ci.failure_cases import changed_case_rows

    working = tmp_path / "benchmark/working"
    (working / "tasks").mkdir(parents=True)
    task = working / "tasks/a.yaml"
    task.write_text("scenario: dc_clos\ntopo_size: s\nproblem: link_down\n")
    (working / "cases.yaml").write_text("cases: [tasks/a.yaml]\n")
    _init_git_repo(tmp_path)
    matrix = "benchmark/working/cases.yaml"
    renamed = "scenario: dc_clos\ntopo_size: s\nfailure: link_down\n"
    task.write_text(renamed)
    assert not changed_case_rows(matrix, base="HEAD", repo=tmp_path)
    task.write_text(renamed + "inject: {host_name: leaf1}\n")
    assert changed_case_rows(matrix, base="HEAD", repo=tmp_path) == [
        yaml.safe_load(task.read_text())
    ]
    task.write_text("scenario: dc_clos\ntopo_size: s\nfailure: bgp_acl_block\n")
    for path in ("benchmark/working/cases.yaml", "benchmark/working/tasks/a.yaml"):
        plan = classify([path])
        resolve(plan, base="HEAD", repo=tmp_path)
        assert [c["id"] for c in plan.failures] == ["bgp_acl_block@dc_clos"], path


def test_kubernetes_utility_modules_check_k8s_lab() -> None:
    for path in (
        "src/nika/net_env/utils/k8s_workload_cache.py",
        "src/nika/net_env/utils/k8s_bootstrap.sh",
    ):
        assert classify([path]).failures == [
            {"failure": "link_flap", "scenario": "k8s_lab"}
        ], path


def test_llmd_lab_change_runs_a_failure_the_lab_supports() -> None:
    from nika.workflows.benchmark.inject_resolve import (
        resolve_inject_params,
        validate_benchmark_case,
    )

    plan = classify(["src/nika/net_env/llmd_lab/controller.startup"])
    resolve(plan, base=None, repo=Path(__file__).parents[2])
    (case,) = plan.failures
    assert case["scenario"] == "llmd_lab"
    assert case["failure"] != "link_flap"
    inject = case.get("inject_params") or resolve_inject_params(
        case["failure"], "llmd_lab", case["topo_size"], seed=case["inject_seed"]
    )
    validate_benchmark_case("llmd_lab", case["failure"], inject, case["topo_size"])


def test_point_to_point_failure_is_not_selected_on_a_shared_lan() -> None:
    from tests.ci.failure_cases import select_failure_case

    for problem in ("link_flap", "link_packet_corruption"):
        case = select_failure_case(problem, scenario="llmd_lab")
        assert case is not None and case["scenario"] != "llmd_lab", problem
    for problem, scenario in (("link_flap", "k8s_lab"), ("link_down", "llmd_lab")):
        assert select_failure_case(problem, scenario)["scenario"] == scenario


def test_working_rows_expand_task_file_references(tmp_path: Path, monkeypatch) -> None:
    from tests.ci import failure_cases

    working = tmp_path / "benchmark/working"
    (working / "tasks").mkdir(parents=True)
    (working / "tasks/a.yaml").write_text(
        "scenario: campus_lan\ntopo_size: s\nfailure: link_down\n"
        "inject: {host_name: router_core_1}\n"
    )
    (working / "cases.yaml").write_text("cases: [tasks/a.yaml]\n")
    monkeypatch.setattr(failure_cases, "REPO", tmp_path)
    failure_cases._working_rows.cache_clear()
    try:
        default = failure_cases.select_failure_case("link_down")
        assert default and default["id"] == "link_down@dc_clos"
        case = failure_cases.select_failure_case("link_down", scenario="campus_lan")
        assert case and case["id"] == "link_down@campus_lan"
        assert case["inject_params"] == {"host_name": "router_core_1"}
    finally:
        failure_cases._working_rows.cache_clear()


def test_changed_task_keeps_its_inject_parameters(tmp_path: Path) -> None:
    from tests.ci.failure_cases import cases_from_dict

    cases = tmp_path / "benchmark/working/cases.yaml"
    cases.parent.mkdir(parents=True)
    cases.write_text("cases: []\n")
    _init_git_repo(tmp_path)
    cases.write_text(
        "cases:\n- {scenario: dc_clos, topo_size: s, failures: [link_down],"
        " inject: {host_name: spine_router_0_0}}\n"
        "- {scenario: dc_clos, topo_size: s, failures: [link_down],"
        " inject: {host_name: spine_router_0_1}}\n"
    )
    plan = classify(["benchmark/working/cases.yaml", "src/nika/failures/support/x.py"])
    resolve(plan, base="HEAD", repo=tmp_path)
    matched = [c for c in plan.failures if c["id"] == "link_down@dc_clos"]
    assert len(matched) == 1
    (entry,) = matched
    assert entry["inject_variants"] == [
        {"host_name": "spine_router_0_0"},
        {"host_name": "spine_router_0_1"},
    ]
    assert [c.inject_params for c in cases_from_dict(entry)] == [
        {"host_name": "spine_router_0_0"},
        {"host_name": "spine_router_0_1"},
    ]


def test_explicit_default_device_profile_keeps_inject_parameters() -> None:
    from tests.ci.failure_cases import select_failure_case

    for scenario, profile in (("min3clos", "nokia_srlinux"), ("dc_clos", "frr")):
        case = select_failure_case(
            "link_down", scenario, {"host_name": "x"}, "s", profile
        )
        assert case and case["inject_params"] == {"host_name": "x"}, scenario
        assert case["env_run_args"] == ([] if scenario == "min3clos" else ["-s", "s"])


def test_isp_support_files_request_the_isp_check() -> None:
    plan = classify(["src/nika/net_env/isp/vtysh.conf"])
    assert {"failure": "link_flap", "scenario": "isp_abilene"} in plan.failures


def test_classify_decouples_resolve_and_scopes_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _jobs("pyproject.toml")["install_full"] == "false"
    assert _jobs("src/nika/workflows/case.py")["install_full"] == "false"
    assert _jobs(".env.example")["install_full"] == "false"
    assert _jobs("scripts/install.sh")["install_full"] == "true"
    assert _jobs("src/nika/workflows/setup/images.py")["install_full"] == "true"
    assert outputs(classify([], event="push"))["install_full"] == "true"

    changed = tmp_path / "changed.txt"
    changed.write_text("src/nika/failures/link_interface/link.py\n")
    state = tmp_path / "plan.json"
    out_file = tmp_path / "classify.out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    main(["classify", "--files", str(changed), "--state", str(state)])
    kv = dict(line.split("=", 1) for line in out_file.read_text().splitlines())
    assert kv["needs_resolve"] == "true"
    assert kv["has_failures"] == "false"
    assert kv["unit"] == "true"

    resolve_out = tmp_path / "resolve.out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(resolve_out))
    main(["resolve", "--state", str(state)])
    resolved_kv = dict(
        line.split("=", 1) for line in resolve_out.read_text().splitlines()
    )
    assert resolved_kv["has_failures"] == "true"
    assert json.loads(resolved_kv["failures"])["include"]


def test_round_robin_failure_cap_covers_diverse_domains() -> None:
    from tests.ci.failure_cases import failure_domain
    from tests.ci.plan import MAX_FAILURE_CASES

    paths = [
        "src/nika/failures/routing_control_plane/bgp/asn_misconfig.py",
        "src/nika/failures/routing_control_plane/ospf.py",
        "src/nika/failures/link_interface/link.py",
        "src/nika/failures/addressing_neighbor_naming/dhcp.py",
        "src/nika/failures/endpoint_application/tls.py",
        "src/nika/failures/forwarding_encapsulation_policy/wireguard.py",
        "src/nika/failures/forwarding_encapsulation_policy/p4_runtime.py",
        "src/nika/failures/management_orchestration_plane/kubernetes.py",
        "src/nika/failures/management_orchestration_plane/sdn.py",
    ]
    existing = [p for p in paths if (Path(__file__).parents[2] / p).is_file()]
    assert len(existing) == len(paths)
    plan = classify(existing)
    resolve(plan, base=None, repo=Path(__file__).parents[2])
    assert len(plan.failures) <= MAX_FAILURE_CASES
    domains = {failure_domain(entry["failure"]) for entry in plan.failures}
    assert len(domains) >= 5


def test_run_failure_cases_reuses_one_session_for_grouped_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import failure_e2e
    from tests.support.failure_catalog import FailureE2ECase

    lifecycle: list[str] = []

    class FakeHarness:
        def _start_env(self, scenario: str, args: list[str]) -> str:
            lifecycle.append(f"setup:{scenario}")
            return "grouped-session"

        def _assert_session_ready(self, session_id: str, scenario: str) -> None:
            lifecycle.append(f"ready:{session_id}")

        def _scenario_kwargs(self, session_id: str) -> dict[str, str]:
            return {"session_id": session_id}

        def _close_session(self, session_id: str) -> None:
            lifecycle.append(f"close:{session_id}")

    def fake_run(case: FailureE2ECase, *, scenario_kwargs=None, **_kwargs):
        assert scenario_kwargs == {"session_id": "grouped-session"}
        assert case.inject_params is not None
        lifecycle.append(f"inject:{case.inject_params['host_name']}")
        return {}

    monkeypatch.setattr(
        failure_e2e, "require_failure_prerequisites", lambda _case: None
    )
    monkeypatch.setattr(failure_e2e, "IntegrationTestCase", FakeHarness)
    monkeypatch.setattr(failure_e2e, "run_failure_e2e", fake_run)
    variants = [
        FailureE2ECase(
            failure="link_down",
            scenario="dc_clos",
            topo_size="s",
            inject_params={"host_name": "spine_router_0_0"},
        ),
        FailureE2ECase(
            failure="link_down",
            scenario="dc_clos",
            topo_size="s",
            inject_params={"host_name": "spine_router_0_1"},
        ),
    ]
    failure_e2e.run_failure_cases(variants)
    assert lifecycle == [
        "setup:dc_clos",
        "ready:grouped-session",
        "inject:spine_router_0_0",
        "inject:spine_router_0_1",
        "close:grouped-session",
    ]


@pytest.mark.parametrize(
    ("error", "redeployed"),
    (
        (RuntimeError("k3s node 'controller' exited during startup: code 1"), True),
        (TimeoutError("lab verification timed out"), False),
        (AssertionError("pod not ready"), False),
    ),
)
def test_run_failure_cases_redeploys_only_a_node_that_exited(
    monkeypatch: pytest.MonkeyPatch, error: Exception, redeployed: bool
) -> None:
    from tests.support import failure_e2e
    from tests.support.failure_catalog import FailureE2ECase

    starts: list[str] = []

    class FakeHarness:
        def _start_env(self, scenario: str, args: list[str]) -> str:
            starts.append(scenario)
            if len(starts) == 1:
                raise error
            return "second"

        def _assert_session_ready(self, session_id: str, scenario: str) -> None:
            pass

        def _scenario_kwargs(self, session_id: str) -> dict[str, str]:
            return {"session_id": session_id}

        def _close_session(self, session_id: str) -> None:
            pass

    monkeypatch.setattr(
        failure_e2e, "require_failure_prerequisites", lambda _case: None
    )
    monkeypatch.setattr(failure_e2e, "IntegrationTestCase", FakeHarness)
    monkeypatch.setattr(failure_e2e, "run_failure_e2e", lambda *_a, **_k: None)
    attempts: list[str] = []
    case = FailureE2ECase(failure="link_flap", scenario="dc_clos")
    if not redeployed:
        with pytest.raises(type(error)):
            failure_e2e.run_failure_case(case, startup_attempts=attempts)
        assert starts == ["dc_clos"] and attempts == []
        return
    with pytest.warns(UserWarning, match="startup redeployed"):
        failure_e2e.run_failure_case(case, startup_attempts=attempts)
    assert starts == ["dc_clos", "dc_clos"]
    assert attempts == [f"RuntimeError: {error}"]


def test_prepare_all_images_scopes_to_requested_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nika.agents.sandbox import backend as sandbox_backend
    from nika.net_env.utils import k8s_workload_cache
    from nika.net_env.utils.sonic import common as sonic_common
    from nika.workflows.setup import images as setup_images

    ensured: list[list[str]] = []
    pruned: list[set[str]] = []

    monkeypatch.setattr(setup_images, "prune_stale_caches", lambda: [])
    monkeypatch.setattr(
        setup_images,
        "ensure_nika_docker_images",
        lambda refs, force_rebuild=False: ensured.append(list(refs)),
    )
    monkeypatch.setattr(
        sonic_common, "ensure_sonic_image", lambda **kw: pytest.fail("ran sonic")
    )
    monkeypatch.setattr(
        k8s_workload_cache,
        "cache_scenario",
        lambda *a, **kw: pytest.fail("ran k8s"),
    )
    monkeypatch.setattr(
        sandbox_backend, "prepare_configured_sandbox_templates", lambda: []
    )
    monkeypatch.setattr(
        setup_images,
        "_prune_stale_images",
        lambda keep: pruned.append(set(keep)) or [],
    )

    setup_images.prepare_all_images(scenarios=["dc_clos"])
    assert ensured[0] and all(
        "srlinux" not in ref and "k3s" not in ref for ref in ensured[0]
    )
    assert len(pruned) == 1
    assert any("telemetry-collector" in ref or "frr" in ref for ref in pruned[0])


def test_engine_shard_image_selection_and_resume_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nika.engine_protocol import TaskInfo
    from tests.benchmark import test_engine_container_e2e as engine_e2e

    fake_task = TaskInfo(
        task_id="dc_clos_link_down_001",
        scenario="dc_clos",
        faults=["link_down"],
        resource_class="light",
        label="dc_clos link_down",
    )
    monkeypatch.setattr(
        engine_e2e,
        "_engine_cases",
        lambda: [pytest.param("dev", fake_task, id="dev-dc_clos_link_down_001")],
    )
    monkeypatch.setattr(engine_e2e, "_fixed_checks", lambda: ["sdn_rest"])
    sel = engine_e2e._shard_image_selection("/tmp/ci-working")
    assert sel["assigned_by_split"] == {"dev": ["dc_clos_link_down_001"]}
    assert sel["needs_sdn"] is True
    assert "sdn_l3_clos" in sel["scenarios"]

    work_dir = tmp_path / "case"
    mode_dir = work_dir / "run"
    native_dir = work_dir / "in_process"

    def resumable(path, mode, image="sha256:eng1", commit="c1"):
        return engine_e2e._can_resume_mode(work_dir, path, mode, image, commit)

    assert not resumable(mode_dir, "engine")
    mode_dir.mkdir(parents=True)
    native_dir.mkdir()
    (work_dir / "comparison.json").write_text(
        json.dumps({"engine": {"accepted": True}, "in_process": {"accepted": True}})
    )
    (mode_dir / "run.json").write_text(
        json.dumps({"provenance": {"engine": {"image": "sha256:eng1"}}})
    )
    (native_dir / "run.json").write_text(
        json.dumps({"provenance": {"engine": {"commit": "c1"}}})
    )
    monkeypatch.delenv("NIKA_CI_ENGINE_RESUME", raising=False)
    assert not resumable(mode_dir, "engine")
    monkeypatch.setenv("NIKA_CI_ENGINE_RESUME", "1")
    assert resumable(mode_dir, "engine")
    assert not resumable(mode_dir, "engine", image="sha256:other")
    assert resumable(native_dir, "in_process")
    assert not resumable(native_dir, "in_process", commit="c2")
