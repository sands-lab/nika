"""Path-to-job rules of the CI planner."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.ci.plan import ARM64, FULL_IMAGES, classify, main, outputs, resolve

pytestmark = pytest.mark.unit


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


def test_docs_run_nothing() -> None:
    out = _jobs("docs/README.md", "README.md", ".github/workflows/nightly.yml")
    assert out["unit"] == "false"
    assert out["has_images"] == "false"
    assert out["has_engine"] == "false"
    assert out["pipeline_kathara"] == "false"


def test_workflow_scripts_run_unit_tests_only() -> None:
    out = _jobs(".github/scripts/dev_nightly.py")
    assert out["unit"] == "true"
    assert out["has_images"] == "false"
    assert out["has_engine"] == "false"


def test_push_runs_everything_on_both_arches() -> None:
    plan = classify([], event="push")
    out = outputs(plan)
    assert json.loads(out["os"]) == ["ubuntu-24.04", ARM64]
    assert _images(out) == set(FULL_IMAGES)
    assert plan.install and plan.published_engine
    assert {f.get("scenario") for f in plan.failures} == {None, "min3clos"}


def test_failure_module_selects_only_that_module() -> None:
    plan = classify(["src/nika/problems/link_interface/link.py"])
    assert plan.failure_modules == {"src/nika/problems/link_interface/link.py"}
    assert not plan.install and not plan.engine and not plan.startup
    assert json.loads(outputs(plan)["os"]) == ["ubuntu-24.04"]


def test_scenario_change_starts_that_scenario() -> None:
    plan = classify(["src/nika/net_env/campus_lan/lab.py"])
    assert plan.startup == {"campus_lan"}
    assert not plan.pipelines
    assert classify(["src/nika/net_env/dc_clos/lab.py"]).pipelines == {"kathara"}


def test_compat_change_runs_published_engine_check() -> None:
    plan = classify(["src/nika/net_env/compat/published_clos.py"])
    assert not plan.images
    assert plan.published_engine


def test_dockerfile_builds_image_and_starts_labs_on_both_arches() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/docker_files/Dockerfile.frr"])
    assert plan.images == {"nika/frr"}
    assert plan.arm64 and plan.startup and plan.pipelines


def test_deleted_dockerfile_builds_no_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    docker_files = "src/nika/net_env/utils/kathara/docker_files/"
    changed = tmp_path / "changed.txt"
    changed.write_text(
        f"{docker_files}Dockerfile.frr\n{docker_files}Dockerfile.removed\n"
    )
    state = tmp_path / "plan.json"
    main(["classify", "--files", str(changed), "--state", str(state)])
    plan = json.loads(state.read_text())
    assert plan["images"] == ["nika/frr"]
    assert plan["startup"]


def test_base_image_rebuilds_its_children() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/docker_files/Dockerfile.base"])
    assert {"nika/base", "nika/fabric-controller"} <= plan.images


def test_routinator_dockerfile_builds_routinator() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/isp/rpki/Dockerfile.routinator"])
    assert "nika/routinator" in plan.images


def test_setup_action_runs_everything() -> None:
    plan = classify([".github/actions/nika-setup/action.yml"])
    assert plan.install and plan.arm64 and plan.engine


def test_benchmark_case_files_select_changed_rows() -> None:
    plan = classify(
        [
            "benchmark/working/cases.yaml",
            "benchmark/working/pool/dc_clos/link_down.yaml",
            "benchmark/releases/0.2.0/README.md",
        ]
    )
    assert plan.case_files == {
        "benchmark/working/cases.yaml",
        "benchmark/working/pool/dc_clos/link_down.yaml",
    }


def test_changed_multi_failure_and_healthy_rows_resolve(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)

    cases = tmp_path / "benchmark/working/cases.yaml"
    cases.parent.mkdir(parents=True)
    cases.write_text("cases: []\n")
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    cases.write_text(
        "cases:\n"
        "- {scenario: dc_clos, topo_size: s, problems: [link_down, bgp_acl_block]}\n"
        "- {scenario: dc_clos, topo_size: s, problem: healthy, inject: {}}\n"
    )
    plan = classify(["benchmark/working/cases.yaml"])
    resolve(plan, base="HEAD", repo=tmp_path)
    assert {c["id"] for c in plan.failures} == {
        "link_down@dc_clos",
        "bgp_acl_block@dc_clos",
    }


def test_core_workflow_runs_user_e2e() -> None:
    plan = classify(["src/nika/workflows/failure/inject.py"])
    assert plan.install
    assert plan.pipelines == {"kathara", "containerlab"}
    assert plan.engine == {"kathara"}


def test_sdn_only_engine_builds_on_amd64() -> None:
    out = _jobs(
        "src/nika/net_env/sdn_l3_clos/lab.py",
        "src/nika/net_env/utils/kathara/docker_files/Dockerfile.onos",
    )
    assert json.loads(out["engine"]) == ["sdn"]
    assert json.loads(out["engine_os"]) == ["ubuntu-24.04"]


def test_audit_skill_scripts_run_unit_tests() -> None:
    plan = classify([".agents/skills/nika-submission-audit/scripts/audit.py"])
    assert plan.unit and not plan.install


def test_unknown_source_path_runs_everything() -> None:
    plan = classify(["src/nika/brand_new/module.py"])
    assert plan.install and plan.engine and plan.startup


def test_every_test_file_run_by_a_ci_job_selects_a_job_beyond_unit() -> None:
    workflow = Path(__file__).parents[2] / ".github/workflows/ci.yml"
    files = set(re.findall(r"\btests/[\w/]+\.py\b", workflow.read_text()))
    files.discard("tests/ci/plan.py")
    assert files
    for path in sorted(files):
        out = _jobs(path)
        jobs = [k for k in _JOB_FLAGS if out[k] == "true"]
        assert jobs, path


def test_changed_task_file_referenced_by_a_matrix_resolves(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
            + list(args),
            check=True,
        )

    working = tmp_path / "benchmark/working"
    (working / "tasks").mkdir(parents=True)
    task = working / "tasks/a.yaml"
    task.write_text("scenario: dc_clos\ntopo_size: s\nproblem: link_down\n")
    (working / "cases.yaml").write_text("cases: [tasks/a.yaml]\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    task.write_text("scenario: dc_clos\ntopo_size: s\nproblem: bgp_acl_block\n")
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
            {"problem": "link_flap", "scenario": "k8s_lab"}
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
    assert case["problem"] != "link_flap"
    inject = case.get("inject_params") or resolve_inject_params(
        case["problem"], "llmd_lab", case["topo_size"], seed=case["inject_seed"]
    )
    validate_benchmark_case("llmd_lab", case["problem"], inject, case["topo_size"])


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
        "scenario: dc_clos\ntopo_size: s\nproblem: link_down\n"
        "inject: {host_name: leaf_router_0_0}\n"
    )
    (working / "cases.yaml").write_text("cases: [tasks/a.yaml]\n")
    monkeypatch.setattr(failure_cases, "REPO", tmp_path)
    failure_cases._working_rows.cache_clear()
    try:
        assert failure_cases.select_failure_case("link_down")["id"].startswith(
            "link_down@"
        )
        assert failure_cases._working_rows()[0]["problem"] == "link_down"
    finally:
        failure_cases._working_rows.cache_clear()


def test_changed_task_keeps_its_inject_parameters(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
            + list(args),
            check=True,
        )

    cases = tmp_path / "benchmark/working/cases.yaml"
    cases.parent.mkdir(parents=True)
    cases.write_text("cases: []\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    cases.write_text(
        "cases:\n- {scenario: dc_clos, topo_size: s, problems: [link_down],"
        " inject: {host_name: spine_router_0_0}}\n"
    )
    plan = classify(["benchmark/working/cases.yaml", "src/nika/problems/support/x.py"])
    resolve(plan, base="HEAD", repo=tmp_path)
    injects = [
        c.get("inject_params") for c in plan.failures if c["id"] == "link_down@dc_clos"
    ]
    assert {"host_name": "spine_router_0_0"} in injects


def test_explicit_default_device_profile_keeps_inject_parameters() -> None:
    from tests.ci.failure_cases import select_failure_case

    for scenario, profile in (("min3clos", "nokia_srlinux"), ("dc_clos", "frr")):
        case = select_failure_case(
            "link_down", scenario, {"host_name": "x"}, "s", profile
        )
        assert case["inject_params"] == {"host_name": "x"}, scenario


def test_isp_support_files_request_the_isp_check() -> None:
    plan = classify(["src/nika/net_env/utils/kathara/isp/vtysh.conf"])
    assert {"problem": "link_flap", "scenario": "isp_abilene"} in plan.failures
