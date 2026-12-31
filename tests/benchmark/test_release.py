"""Unit tests for frozen ``nika-bench`` releases and Dev/Test splits."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from nika.release.catalog import (
    RUN_CONFIG_FILENAME,
    BenchmarkRelease,
    ReleaseError,
    ensure_release_images,
    load_release,
    load_release_from_dir,
    verify_dev_test_isolation,
    verify_engine,
)
from nika.release.freeze import (
    freeze_release,
    freeze_split_release,
)
from nika.workflows.benchmark.run import run_benchmark_from_release
from nika.workflows.benchmark.run_settings import preflight_release
from tests.benchmark.trial_helpers import (
    ROW_A,
    mini_cases_yaml,
    published_engine,
)

pytestmark = pytest.mark.contract


@pytest.fixture(scope="module")
def frozen_release(tmp_path_factory) -> BenchmarkRelease:
    """Freeze one read-only template. Each manifest edit and run owns its copy."""
    tmp_path = tmp_path_factory.mktemp("frozen")
    return freeze_release(
        version="mini",
        source_cases=mini_cases_yaml(tmp_path / "cases_src.yaml", [ROW_A]),
        out_dir=tmp_path / "releases" / "mini",
    )


@pytest.fixture
def release_dir(frozen_release, tmp_path: Path) -> Path:
    return shutil.copytree(frozen_release.root, tmp_path / "releases" / "mini")


@pytest.fixture
def release(release_dir: Path) -> BenchmarkRelease:
    return load_release_from_dir(release_dir, split="dev")


def test_sha256_ref_rejected() -> None:
    with pytest.raises(ReleaseError, match="Digest-based"):
        load_release("nika-bench@sha256:" + "a" * 64, split="dev")


def test_published_0_2_0_release_preflight(published_release) -> None:
    """The documented release must load and pass its complete contract gate."""
    release = load_release("0.2.0", split="test", read_tasks=None)
    assert release.case_count == 85
    assert release.n_trials == 3
    with (
        published_engine(published_release("0.2.0", "test")),
        patch("nika.release.catalog.ensure_nika_docker_images") as build,
    ):
        assert preflight_release(release, check_images=False) == 85
        assert preflight_release(release) == 85
        ensure_release_images(release)
        build.assert_not_called()


@pytest.mark.parametrize("selection", ["core", "vendor", "legacy-vendor"])
def test_pinned_run_leaves_lab_images_to_engine_but_checks_licenses(
    tmp_path: Path, selection: str, published_release
) -> None:
    release = published_release("0.2.0", "test")
    with (
        published_engine(release) as engine,
        patch("nika.workflows.benchmark.release_plan.release_task_rows") as rows,
        patch("nika.workflows.benchmark.licensed.require_licensed_images") as licenses,
        patch(
            "nika.workflows.benchmark.release_plan.collect_images_for_cases"
        ) as collect,
        patch("nika.release.catalog.ensure_nika_docker_images") as build,
        patch("nika.workflows.benchmark.run.run_benchmark_trials") as runner,
    ):
        tasks = engine.list_tasks.return_value.tasks
        # A core selection must ignore unselected vendor rows. Only an old
        # engine without platform metadata needs the local release file.
        tasks[1] = tasks[1].model_copy(
            update={
                "slice": "vendor_twin",
                "vendor_tier": "A",
                "router_platform": None if selection == "legacy-vendor" else "iosxr",
            }
        )
        task = tasks[0] if selection == "core" else tasks[1]
        rows.return_value = {task.task_id: {"scenario": "iosxr_simple_bgp"}}
        run_benchmark_from_release(
            release.version,
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(tmp_path / "run"),
            task_ids=[task.task_id],
            yes=True,
        )
        if selection == "legacy-vendor":
            rows.assert_called_once_with(release.version, release.split)
            licenses.assert_called_once_with([rows.return_value[task.task_id]])
        else:
            rows.assert_not_called()
            if selection == "vendor":
                licenses.assert_called_once_with(
                    [{"scenario": task.scenario, "device_profile": "iosxr"}]
                )
            else:
                licenses.assert_not_called()
        collect.assert_not_called()
        build.assert_not_called()
        assert runner.call_args.kwargs["check_images"] is True


def test_vm_plan_releases_preflight_before_decorating_grid(
    tmp_path: Path, published_release
) -> None:
    from nika.benchmark_engine import benchmark_engine

    release = published_release("0.2.0", "test")
    with (
        published_engine(release) as engine,
        patch("nika.workflows.benchmark.run.firecracker_enabled", return_value=True),
        patch("nika.workflows.benchmark.release_plan.release_task_rows") as rows,
        patch("nika.workflows.benchmark.release_plan.engine_variant") as variant,
        patch("nika.workflows.benchmark.run.run_benchmark_trials") as runner,
    ):

        def build_variant(image, version, split, images, scenario):
            assert benchmark_engine() is not engine
            assert (version, split) == (release.version, release.split)
            return {"scenario": scenario}

        variant.side_effect = build_variant
        tasks = engine.list_tasks.return_value.tasks
        selectors = [tasks[1].task_id, tasks[0].task_id]
        run_benchmark_from_release(
            release.version,
            "mock",
            None,
            None,
            None,
            result_dir=str(tmp_path / "run"),
            task_ids=selectors,
            yes=True,
        )
        rows.assert_not_called()
        args = runner.call_args.kwargs
        assert args["task_ids"] == selectors
        assert [(t.case_key, t.engine_vm) for t in args["all_trials"]] == [
            (task.task_id, {"scenario": task.scenario})
            for _ in range(release.n_trials)
            for task in tasks
        ]


def test_build_provenance_accepts_observed_host_facts_without_remote_probe() -> None:
    from nika.engine_protocol import EngineDescription, HostInfo
    from nika.release.provenance import build_provenance, run_results_fields

    with patch(
        "nika.runtime.shared.host_info.local_host_info",
        side_effect=AssertionError("should not probe local host"),
    ):
        prov = build_provenance(
            None,
            commit="deadbeef",
            dirty=False,
            host_facts=HostInfo(docker="27.1.0", kernel="6.8.0"),
        )
        assert prov["host"] == {"docker": "27.1.0", "kernel": "6.8.0"}

        unavailable = run_results_fields(
            None,
            commit="deadbeef",
            dirty=True,
            host_facts={"docker": None, "kernel": None},
        )
        assert unavailable["provenance"]["host"] == {"docker": None, "kernel": None}

        desc = EngineDescription(
            api_versions=[1],
            release_id="nika-bench",
            release_version="0.2.0",
            host=HostInfo(docker="26.0.0", kernel="6.6.0"),
        )
        from_engine = build_provenance(desc, commit="deadbeef", dirty=False)
        assert from_engine["host"] == {"docker": "26.0.0", "kernel": "6.6.0"}

    with patch(
        "nika.runtime.shared.host_info.local_host_info",
        return_value=HostInfo(docker="25.0.0", kernel="6.1.0"),
    ) as fallback:
        default_prov = build_provenance(None, commit="deadbeef", dirty=False)
        fallback.assert_called_once_with()
        assert default_prov["host"] == {"docker": "25.0.0", "kernel": "6.1.0"}


def test_timed_release_faults_cover_the_default_trial_budget(
    published_release,
) -> None:
    """Worker expiry must not invalidate a legitimate long benchmark trial."""
    from nika.failures.registry import get_failure_class
    from nika.run_config.schema import BenchmarkSettings

    timed_faults = {
        "sender_resource_contention",
        "receiver_resource_contention",
        "tcp_syn_flood_attack",
    }
    timeout = BenchmarkSettings.model_fields["case_timeout_sec"].default
    for split in ("dev", "test"):
        release = published_release("0.2.0", split)
        for row in release.cases:
            if row["failure"] in timed_faults:
                cls = get_failure_class(row["failure"])
                params = cls.Params.model_validate(row["inject"])
                assert params.duration > timeout, (release.split, row)


def _edit_manifest(root: Path, *, digest=None, **fields) -> None:
    path = root / "RELEASE.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    manifest.update(fields)
    if digest is not None:
        manifest["splits"]["dev"]["sha256"] = digest
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


class TestManifestContracts:
    """Contract A: refuse versions and task files this NIKA cannot vouch for."""

    def test_supported_versions_and_matching_hash_load(self, release_dir):
        evaluation = {
            "max_trial_sec": 2400,
            "access": {"tools": ["*"], "node_roles": ["host"]},
            "submission_modes": ["structured"],
            "validity": {"max_harness_rate": 0.1},
        }
        digest = hashlib.sha256((release_dir / "dev.yaml").read_bytes()).hexdigest()
        _edit_manifest(release_dir, digest=digest, evaluation=evaluation)
        release = load_release_from_dir(release_dir, split="dev")
        assert release.case_count == 1
        assert release.access.policy.node_roles == ["host"]
        assert release.max_trial_sec == 2400
        assert release.submission_modes == ("structured",)
        assert release.max_harness_rate == 0.1

    def test_named_release_must_match_its_manifest(self, release_dir):
        _edit_manifest(release_dir, version="local")
        with patch("nika.release.catalog.RELEASES_DIR", release_dir.parent):
            for ref in ("mini", "mini/", "./mini", "nika-bench@mini"):
                with pytest.raises(ReleaseError, match="version"):
                    load_release(ref)
            assert load_release(str(release_dir)).version == "local"
            assert load_release_from_dir(release_dir).version == "local"

    def test_offline_grading_and_audit_select_their_own_engine(
        self, release_dir, tmp_path
    ):
        from contextlib import nullcontext

        from nika.benchmark_engine.engine import BenchmarkEngine
        from nika.release.catalog import use_local_engine_release
        from nika.workflows.benchmark.engine_lifecycle import trial_scorer

        external = shutil.copytree(release_dir, tmp_path / "external")
        (release_dir / "dev.yaml").rename(release_dir / "test.yaml")
        pin = {"image": "local/mini", "api": {"version": 1}}
        _edit_manifest(
            release_dir,
            splits={"test": {}},
            default_split_for_release="test",
            engine=pin,
        )
        slot = tmp_path / "results" / "trials" / "case"
        slot.mkdir(parents=True)
        (slot.parent.parent / RUN_CONFIG_FILENAME).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "version": "mini",
                    "provenance": {"engine": {"release": "mini", "image": None}},
                }
            )
        )
        local = BenchmarkEngine()
        client = object()
        with (
            patch("nika.release.catalog.RELEASES_DIR", release_dir.parent),
            patch(
                "nika.workflows.benchmark.engine_lifecycle.release_engine_client",
                return_value=nullcontext((client, "image")),
            ) as connect,
        ):
            with trial_scorer(slot, local, release="mini") as scorer:
                assert scorer is local
            connect.assert_not_called()
            with (
                use_local_engine_release(("mini", external)),
                trial_scorer(
                    slot, local, release="mini", audit_root=tmp_path / "audit"
                ) as scorer,
            ):
                assert scorer is client
            assert connect.call_args.args[0] == pin

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"id": "other"}, "benchmark id"),
            ({"version": ["mini"]}, "release version"),
            ({"defaults": {"n_trials": True}}, "n_trials"),
            ({"defaults": {"n_trials": 1.5}}, "n_trials"),
            ({"images": {"required": 12}}, "images.required"),
            ({"tools": {"allowed_mcp_servers": [{}]}}, "allowed_mcp_servers"),
            ({"splits": {"dev": {"cases_file": []}}}, "cases_file"),
            ({"splits": {"dev": {"cases_file": "../src.yaml"}}}, "cases_file"),
            ({"engine": {"api": {"version": 1}}}, "engine.tag"),
            (
                {"engine": {"tag": "v9.0.0", "api": {"version": 99}}},
                "Engine API version 99",
            ),
            ({"schema_version": 99}, "run-record schema version 99"),
            ({"schema_version": True}, "run-record schema version must be"),
            ({"schema_version": "1"}, "run-record schema version must be"),
            ({"engine": {"api": 1}}, "engine.api.version must be"),
            ({"engine": {"tag": "v9.0.0"}}, "engine.api.version must be"),
            ({"evaluation": {"access": {"hosts": ["*"]}}}, "evaluation.access"),
            ({"evaluation": {"max_trial_sec": 0}}, "evaluation.max_trial_sec"),
            ({"evaluation": {"submission_modes": ["free"]}}, "submission_modes"),
            (
                {"evaluation": {"validity": {"max_harness_rate": 1.5}}},
                "max_harness_rate",
            ),
            ({"evaluation": {"validity": {"min_steps": 1}}}, "evaluation.validity"),
            ({"evaluation": {"submission_modes": [{}]}}, "submission_modes"),
            ({"evaluation": False}, "evaluation"),
            ({"splits": {"dev": 34}}, "splits.dev"),
            ({"splits": {"dev": {"case_count": True}}}, "case_count"),
            ({"tools": 22}, "tools"),
        ],
    )
    def test_invalid_manifest_is_refused(
        self, release_dir, fields: dict, message: str
    ) -> None:
        _edit_manifest(release_dir, **fields)
        with pytest.raises(ReleaseError, match=message):
            load_release_from_dir(release_dir, split="dev")

    def test_pinned_catalog_counts_omitted_splits_without_live_task_validation(
        self, release_dir
    ):
        for split in ("dev", "test"):
            (release_dir / f"{split}.yaml").write_text(
                "cases: [{scenario: retired, problem: healthy}]"
            )
        _edit_manifest(
            release_dir,
            splits={"dev": {}, "test": {}},
            engine={"tag": "v9.0.0", "api": {"version": 1}},
        )
        release = load_release_from_dir(release_dir)
        assert release.case_count == release.splits["test"]["case_count"] == 1
        assert release.cases[0]["failure"] == "healthy"

    def test_drifted_task_file_is_refused(self, release_dir):
        _edit_manifest(release_dir, digest="0" * 64)
        (release_dir / "dev.yaml").write_text("cases: [")
        with pytest.raises(ReleaseError, match="does not match the sha256"):
            load_release_from_dir(release_dir, split="dev")

    def test_mismatched_engine_is_refused(self, release_dir, subtests) -> None:
        from nika.benchmark_engine.protocol import EngineDescription

        digest = hashlib.sha256((release_dir / "dev.yaml").read_bytes()).hexdigest()
        _edit_manifest(release_dir, digest=digest)
        release = load_release_from_dir(release_dir, split="dev")
        fields = {
            "api_versions": [1],
            "release_id": release.id,
            "release_version": release.version,
            "task_file_sha256": {"dev.yaml": digest},
        }

        verify_engine(release, EngineDescription(**fields))
        for field, value, message in (
            ("api_versions", [99], "engine API versions"),
            ("release_version", "9.9.9", "not nika-bench@mini"),
            ("task_file_sha256", {"dev.yaml": "0" * 64}, "does not match"),
        ):
            with subtests.test(field=field), pytest.raises(ReleaseError, match=message):
                verify_engine(release, EngineDescription(**(fields | {field: value})))

    def test_pinned_engine_release_does_not_run_in_process(
        self, tmp_path: Path, release_dir
    ) -> None:
        from nika.benchmark_engine.container import EngineContainerError

        _edit_manifest(
            release_dir,
            engine={"tag": "v9.0.0", "api": {"version": 1}},
        )
        release = load_release_from_dir(release_dir, split="dev")

        # The run needs the engine built from the pinned tag, never this NIKA's.
        with pytest.raises(EngineContainerError, match="v9.0.0"):
            run_benchmark_from_release(
                release_ref="mini",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model=None,
                max_steps=None,
                release=release,
                result_dir=str(tmp_path / "results"),
                check_images=False,
            )

    @pytest.mark.parametrize(
        ("evaluation", "settings", "message"),
        [
            ({}, {"node_roles": ["host"]}, "fixes the agent's access policy"),
            ({"max_trial_sec": 600}, {"timeout": 1800}, "evaluation.max_trial_sec"),
            ({"submission_modes": ["structured"]}, {"mode": "unstructured"}, "not"),
        ],
    )
    def test_run_settings_that_conflict_with_the_release_are_refused(
        self, release_dir, evaluation: dict, settings: dict, message: str
    ) -> None:
        from nika.benchmark_engine.protocol import AccessPolicy, AgentAccess
        from nika.run_config.schema import AgentSubmissionSettings
        from nika.workflows.benchmark.run_settings import check_run_settings

        _edit_manifest(release_dir, evaluation=evaluation)
        release = load_release_from_dir(release_dir, split="dev")
        configured = AgentAccess(
            role="custom",
            policy=AccessPolicy(node_roles=settings.get("node_roles", ["*"])),
        )
        submission = AgentSubmissionSettings.model_construct(
            mode=settings.get("mode", "structured")
        )
        with (
            patch("nika.mcp.gateway.access.configured_access", return_value=configured),
            patch(
                "nika.agents.config.resolve_agent_timeout",
                return_value=settings.get("timeout", 600),
            ),
            patch(
                "nika.agents.config.resolve_submission_settings",
                return_value=submission,
            ),
        ):
            if "mode" in settings:
                # Host-run agents choose no submission mode.
                check_run_settings(release, agent_type="oracle")
            with pytest.raises(ReleaseError, match=message):
                check_run_settings(release, agent_type="byo.langgraph")

    def test_remote_engine_refuses_agents_that_read_local_ground_truth(
        self, release_dir
    ) -> None:
        from nika.workflows.benchmark.run_settings import check_run_settings

        _edit_manifest(release_dir, engine={"tag": "abc123", "api": {"version": 1}})
        release = load_release_from_dir(release_dir, split="dev")
        with patch("nika.remote.config.is_remote_enabled", return_value=True):
            with pytest.raises(ReleaseError, match="without NIKA Remote"):
                check_run_settings(release, agent_type="oracle")
            check_run_settings(release, agent_type="byo.langgraph")


class TestFreezeRelease:
    def test_freeze_writes_versioned_manifest(self, frozen_release) -> None:
        from nika.evaluator.validity import DEFAULT_MAX_HARNESS_RATE

        release = frozen_release
        assert release.scoring["id"] == "rule-based"
        assert release.cases[0]["root_causes"]
        assert release.version == "mini"
        assert release.case_count == 1
        manifest = yaml.safe_load(
            (release.root / "RELEASE.yaml").read_text(encoding="utf-8")
        )
        assert "benchmark_digest" not in manifest
        assert "scenario_problem_pin" not in manifest
        assert manifest["schema_version"] == 1
        assert "cases_sha256" not in manifest["splits"]["dev"]
        assert manifest["splits"]["dev"]["case_count"] == 1
        reloaded = load_release_from_dir(release.root, split=None)
        assert reloaded.split == "dev"
        assert reloaded.max_harness_rate == DEFAULT_MAX_HARNESS_RATE

    @pytest.mark.parametrize("version", ["", "../other"])
    def test_freeze_rejects_unsafe_versions(self, tmp_path, version):
        source = mini_cases_yaml(tmp_path / "src.yaml", [ROW_A])
        with (
            patch("nika.release.catalog.RELEASES_DIR", tmp_path / "releases"),
            pytest.raises(ReleaseError, match="version"),
        ):
            freeze_release(version=version, source_cases=source)
        assert list(tmp_path.iterdir()) == [source]

    def test_local_freeze_preserves_an_existing_release(self, release_dir, tmp_path):
        before = {path: path.read_bytes() for path in release_dir.iterdir()}
        with pytest.raises(ReleaseError, match="already exists"):
            freeze_release(
                version="other",
                source_cases=mini_cases_yaml(tmp_path / "src.yaml", [ROW_A]),
                out_dir=release_dir,
            )
        assert {path: path.read_bytes() for path in release_dir.iterdir()} == before

    def test_semantic_context_overlap_is_rejected(self) -> None:
        base = {
            "scenario": "dc_clos",
            "topo_size": "s",
            "failure": "link_down",
        }
        dev = [{**base, "inject": {"host_name": "pc_0_0", "intf_name": "eth0"}}]
        test = [{**base, "inject": {"host_name": "pc_0_1", "intf_name": "eth0"}}]
        with pytest.raises(ReleaseError, match="semantic isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    def test_freeze_rejects_shared_network_before_writing_release(self, tmp_path):
        dns = {
            "scenario": "dc_clos",
            "topo_size": "m",
            "failure": "dns_record_error",
            "inject": {
                "host_name": "dns_server",
                "target_domain": "local",
                "target_website": "web-12",
            },
        }
        dev = [ROW_A, dns]
        test = [{**ROW_A, "topo_size": "m"}, {**dns, "topo_size": "s"}]
        # Isolation resolves defaults, but this deployment accepts only implicit ones in YAML.
        explicit = [dict(row, backend="kathara", device_profile="frr") for row in test]
        for variant in (test, explicit):
            with pytest.raises(ReleaseError, match="network isolation"):
                verify_dev_test_isolation(dev_cases=dev, test_cases=variant)
            # Published editions retain the rules under which they were frozen.
            verify_dev_test_isolation(
                dev_cases=dev, test_cases=variant, require_unseen_networks=False
            )
        for split, rows in (("dev", dev), ("test", test)):
            (tmp_path / f"{split}.yaml").write_text(yaml.safe_dump({"cases": rows}))
        destination = tmp_path / "candidate-release"
        with pytest.raises(ReleaseError, match="network isolation"):
            freeze_split_release(
                version="candidate", source_dir=tmp_path, out_dir=destination
            )
        assert not destination.exists()

    @pytest.mark.parametrize("scenario", ["isp_abilene", "isp_abilene_ebgp_rtbh"])
    def test_isp_graph_cannot_cross_splits_via_another_protocol_or_vendor(
        self, scenario
    ):
        dev = [{"scenario": "isp_abilene", "failure": "link_down", "igp": "ospf"}]
        test = [
            {
                "scenario": scenario,
                "failure": "link_down",
                "backend": "containerlab" if scenario == "isp_abilene" else "kathara",
                "device_profile": "nokia_srlinux"
                if scenario == "isp_abilene"
                else "frr",
            }
        ]
        with pytest.raises(ReleaseError, match="network isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[0]["scenario"] = "isp_geant"
        verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    @pytest.mark.parametrize("scenario", ["k8s_lab", "llmd_lab"])
    def test_fixed_cluster_requires_different_fault_components(self, scenario):
        def link(node):
            iface = {"kind": "interface", "node": node, "name": "eth0"}
            root = {"fault_type": "link_down", "resource": iface}
            return {
                "scenario": scenario,
                "failure": "link_down",
                "inject": {"host_name": node, "intf_name": "eth0"},
                "root_causes": [root],
            }

        dev, test = [link("worker1")], [link("worker2")]
        verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[0]["root_causes"] = dev[0]["root_causes"]
        with pytest.raises(ReleaseError, match="network isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[0].pop("root_causes")
        with pytest.raises(ReleaseError, match="requires resolved root_causes"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    def test_multi_fault_tasks_compare_individual_taxonomy(self, release):
        dev = [
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "failure": "link_down+dns_record_error",
            }
        ]
        test = [
            {"scenario": "dc_clos", "topo_size": "m", "failure": failure}
            for failure in ("link_down", "dns_record_error")
        ]
        verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        release.cases[0].update(dev[0], failures=["link_down", "dns_record_error"])
        assert preflight_release(release, check_images=False) == 1
        test[1]["failure"] = "bgp_acl_block"
        with pytest.raises(ReleaseError, match="failure sets differ"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    @pytest.mark.parametrize(
        ("registry", "empty", "message"),
        [
            (
                "nika.release.catalog.list_all_net_envs",
                {},
                "Missing scenarios",
            ),
            ("nika.failures.registry.failure_names", [], "Missing failures"),
        ],
    )
    def test_preflight_rejects_missing_dependencies(
        self, release, registry, empty, message
    ):
        with (
            patch(registry, return_value=empty),
            pytest.raises(ReleaseError, match=message),
        ):
            preflight_release(release, check_images=False)

    def test_preflight_ensures_images(self, release):
        with patch("nika.release.catalog.ensure_nika_docker_images") as ensure:
            preflight_release(release, check_images=True)
            ensure.assert_called_once()
            assert ensure.call_args.args[0] == list(
                release.images.get("required") or []
            )

            ensure.side_effect = RuntimeError("boom")
            with pytest.raises(ReleaseError, match="Required Docker images"):
                preflight_release(release, check_images=True)


@pytest.mark.parametrize("case_timeout", [2400, 60])
def test_run_from_release_writes_job_metadata(tmp_path, release, case_timeout):
    result_dir = tmp_path / "results"
    runs_dir = tmp_path / "benchmark_runs"
    written: dict[str, dict] = {}

    def _capture_written(*_args, **_kwargs) -> list[str]:
        # Run config and progress exist (post-confirm) before trials start.
        job_doc = json.loads((result_dir / RUN_CONFIG_FILENAME).read_text("utf-8"))
        progress_doc = runs_dir / f"{job_doc['run_id']}.json"
        written["progress"] = json.loads(progress_doc.read_text("utf-8"))
        return []

    with (
        patch("nika.release.catalog.RELEASES_DIR", tmp_path / "releases"),
        patch(
            "nika.workflows.benchmark.batch_scheduler.run_trials_batch",
            side_effect=_capture_written,
        ) as run_trials,
        patch(
            "nika.metrics.run_progress.benchmark_runs_dir",
            lambda: runs_dir,
        ),
    ):
        run_benchmark_from_release(
            release_ref="mini",
            split="dev",
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=None,
            result_dir=str(result_dir),
            case_timeout=case_timeout,
            check_images=False,
            release=release,
        )

    job_path = result_dir / RUN_CONFIG_FILENAME
    assert job_path.is_file()
    assert (result_dir / "run.json").is_file()
    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["benchmark_id"] == "nika-bench"
    assert job["version"] == "mini"
    assert job["split"] == "dev"
    assert "benchmark_digest" not in job
    assert "cases_sha256" not in job
    assert job["case_count"] == 1
    assert job["n_trials"] == 3
    assert job["run_id"] and "job_id" not in job
    assert job["scoring"]["id"] == "rule-based"
    assert "nika_git_commit" in job
    assert job["official"] is True
    lock = json.loads((result_dir / "RELEASE.lock.json").read_text())
    assert lock.items() <= job.items()
    assert lock["run_id"] == job["run_id"]
    assert job["case_timeout_sec"] == case_timeout
    assert run_trials.call_args.kwargs["case_timeout"] == case_timeout
    assert "run_judge" not in run_trials.call_args.kwargs

    progress = written["progress"]
    assert progress["status"] == "running"
    assert progress["total_trials"] == 3
    assert progress["pending_trials"] == 3
    assert progress["result_dir"] == str(result_dir.resolve())
    assert progress["agent_type"] == "mock"
    assert progress["model"] == "mock-v1"


@pytest.mark.parametrize(
    "error", [OSError("write failed"), KeyboardInterrupt("write failed")]
)
def test_split_freeze_cleans_its_staging_on_write_failure(tmp_path, error):
    source = tmp_path / "source"
    source.mkdir()
    for split in ("dev", "test"):
        (source / f"{split}.yaml").write_text("cases: []")
    with patch.object(Path, "write_bytes", side_effect=error):
        with pytest.raises(type(error), match="write failed"):
            freeze_split_release(
                version="9.8.7", source_dir=source, out_dir=tmp_path / "release"
            )
    assert list(tmp_path.iterdir()) == [source]
