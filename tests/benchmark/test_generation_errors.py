"""Candidate generation failures and ownership of the output tree."""

import pytest

from nika.failures.support.benchmark_targets import NoValidTargetError
from nika.workflows.benchmark import generate
from nika.workflows.benchmark.inject_resolve import (
    resolve_multi_inject_params,
    validate_benchmark_case,
)

pytestmark = pytest.mark.contract


def _build(monkeypatch, error):
    def enumerate_targets(*args, **kwargs):
        raise error

    monkeypatch.setattr(generate, "enumerate_inject_params", enumerate_targets)
    return generate.build_failure_cases(
        failure="link_down", scenario="dc_clos", topo_size="s", deploy_options=None
    )


def test_no_valid_target_is_an_explicit_rejection(monkeypatch):
    cases, rejected = _build(monkeypatch, NoValidTargetError("no eligible link"))
    assert cases == []
    assert len(rejected) == 1
    assert "no eligible link" in rejected[0]["error"]


def test_generator_errors_propagate(monkeypatch):
    error = ValueError("invalid generated configuration")
    with pytest.raises(RuntimeError, match="Cannot enumerate targets") as result:
        _build(monkeypatch, error)
    assert result.value.__cause__ is error


def test_pmtu_combination_selects_eligible_native_deployment_targets():
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.platforms.fault_ops import native_router_profile

    failures = ["mtu_mismatch", "icmp_frag_needed_filter_misconfiguration"]
    options = {"device_profile": "iosxr"}
    env = load_offline_net_env("campus_lan", "s", **options)
    for seed in range(10):
        injects = resolve_multi_inject_params(
            failures, "campus_lan", "s", seed=seed, deploy_options=options
        )
        host = injects["mtu_mismatch"]["host_name"]
        assert native_router_profile(env, host) != "iosxr"
        assert injects[failures[1]]["host_name"] == host
        for name, inject in injects.items():
            validate_benchmark_case(
                "campus_lan", name, inject, "s", deploy_options=options, net_env=env
            )


def test_shared_deployment_matches_fresh_failure_generation(monkeypatch):
    failures = ["link_down", "host_missing_ip", "link_down"]
    specs = [(failure, "dc_clos", "s", None) for failure in failures]
    fresh = [
        generate.build_failure_cases(
            failure=failure, scenario="dc_clos", topo_size="s", deploy_options=None
        )
        for failure in failures
    ]
    loads = []
    load = generate.load_offline_net_env

    def tracked_load(*args, **kwargs):
        loads.append((args, kwargs))
        return load(*args, **kwargs)

    monkeypatch.setattr(generate, "load_offline_net_env", tracked_load)
    shared = list(generate.iter_generated_failure_cases(specs))
    assert len(loads) == 1
    assert [(rows, rejected) for _, _, _, rows, rejected in shared] == fresh


def test_catalog_rejections_keep_declaration_order_across_deployments(monkeypatch):
    specs = [
        ("link_down", "dc_clos", "s", None),
        ("link_down", "campus_lan", "s", None),
        ("host_missing_ip", "dc_clos", "s", None),
    ]
    monkeypatch.setattr(generate, "iter_failure_case_specs", lambda: iter(specs))
    monkeypatch.setattr(
        generate, "enumerate_inject_params", lambda *a, **kw: [{"host_name": "absent"}]
    )
    _, report = generate.build_candidate_catalog()
    assert [
        (r["failure"], r["scenario"], r["topo_size"], r["reason"])
        for r in report["rejected"]
    ] == [
        (failure, scenario, size, "case_validation_failed")
        for failure, scenario, size, _ in specs
    ]


@pytest.fixture
def generate_pool(monkeypatch):
    monkeypatch.setattr(generate, "iter_failure_case_specs", lambda: iter(()))

    def run(root, *scenarios):
        monkeypatch.setattr(
            generate,
            "_healthy_specs",
            lambda _: [(name, "", None) for name in scenarios],
        )
        return generate.generate_candidate_catalog(out_path=root)

    return run


def test_generation_removes_only_retired_candidates(tmp_path, generate_pool):
    pool = tmp_path / "pool"
    generate_pool(pool, "campus_lan", "dc_clos")
    current = pool / "campus_lan" / "healthy.yaml"
    retired = pool / "dc_clos" / "healthy.yaml"
    saved = current.stat()
    (pool / "empty").mkdir()
    note = retired.with_name("notes.txt")
    note.write_text("mine")
    result, report = generate_pool(pool, "campus_lan")
    assert result == pool and report["summary"]["candidate_files"] == 1
    after = current.stat()
    assert (after.st_ino, after.st_mtime_ns) == (saved.st_ino, saved.st_mtime_ns)
    assert not retired.exists()
    assert (pool / "empty").is_dir() and note.read_text() == "mine"


@pytest.mark.parametrize(
    "conflict", ["foreign", "mismatch", "target", "linked-dir", "linked-temp"]
)
def test_generation_checks_all_destinations_before_writing(
    tmp_path, generate_pool, conflict
):
    pool = tmp_path / "pool"
    generate_pool(pool, "dc_clos")
    original = pool / "dc_clos" / "healthy.yaml"
    protected = tmp_path / "notes"
    protected.write_text("mine")
    target = pool / "campus_lan" / "healthy.yaml"
    if conflict == "linked-dir":
        target.parent.symlink_to(original.parent, target_is_directory=True)
    else:
        target.parent.mkdir()
        if conflict == "linked-temp":
            target.with_name(".healthy.yaml.tmp").symlink_to(protected)
        elif conflict == "mismatch":
            target.write_bytes(original.read_bytes())
        elif conflict == "target":
            target.write_text("mine: true")
        else:
            (pool / "settings.yaml").write_text("mine: true")

    def snapshot():
        return {
            p.relative_to(pool): p.readlink()
            if p.is_symlink()
            else p.read_bytes()
            if p.is_file()
            else None
            for p in pool.rglob("*")
        }

    before = snapshot()
    with pytest.raises(ValueError):
        generate_pool(pool, "campus_lan", "simple_bgp")
    assert snapshot() == before and protected.read_text() == "mine"
