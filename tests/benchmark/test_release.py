"""Unit tests for frozen ``nika-bench`` releases and Dev/Test splits."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from nika.workflows.benchmark.release import (
    JOB_FILENAME,
    ReleaseError,
    freeze_release,
    freeze_split_release,
    load_release,
    load_release_from_dir,
    verify_engine,
    preflight_release,
    verify_dev_test_isolation,
)
from nika.workflows.benchmark.run import run_benchmark_from_release

pytestmark = pytest.mark.contract


def _mini_cases_yaml(path: Path) -> Path:
    payload = {
        "seed": 42,
        "cases": [
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "problem": "link_down",
                "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
            }
        ],
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


class TestReleaseRefs:
    def test_sha256_ref_rejected(self) -> None:
        with pytest.raises(ReleaseError, match="Digest-based"):
            load_release(
                "nika-bench@sha256:226d3209e3c3c46aade8c37ecd989642ae73692f0d9f149995954553e41474d1",
                split="dev",
            )


@pytest.mark.parametrize("version", ["0.2.0", "0.2.1"])
def test_published_0_2_releases_preflight(monkeypatch, version) -> None:
    """Published 0.2.x releases must load and pass their complete contract gate."""
    from contextlib import nullcontext
    from nika.benchmark_engine.engine import BenchmarkEngine

    release = load_release(version, split="test", read_tasks=None)

    monkeypatch.setattr(
        "nika.benchmark_engine.release_engine_client",
        lambda *a, **kw: nullcontext((BenchmarkEngine(), "test")),
    )
    assert release.case_count == 85
    assert release.n_trials == 3
    assert release.revision == "0.2"
    preflight_release(release, check_images=False)


def test_revision_helpers_and_selector_defaults_to_latest_patch() -> None:
    from nika.workflows.benchmark.release import (
        DEFAULT_RELEASE_VERSION,
        benchmark_revision,
        is_patch_release,
        normalize_version_selector,
        revision_base_version,
    )

    assert DEFAULT_RELEASE_VERSION == "0.2.1"
    assert benchmark_revision("0.2.1") == "0.2"
    assert benchmark_revision("0.2.0") == "0.2"
    assert revision_base_version("0.2.1") == "0.2.0"
    assert is_patch_release("0.2.1") is True
    assert is_patch_release("0.2.0") is False
    assert normalize_version_selector("0.2") == "0.2.1"
    assert normalize_version_selector("0.2.0") == "0.2.0"
    assert normalize_version_selector("0.2.1") == "0.2.1"
    assert normalize_version_selector("0.1") == "0.1.0"


def test_deprecated_release_loads_but_does_not_run(tmp_path) -> None:
    """0.2.0 stays readable for leaderboard checks and is refused before deploying."""
    release = load_release("0.2.0", split="test", read_tasks=None)
    assert release.case_count == 85
    with (
        patch(
            "nika.workflows.benchmark.run.release_engine",
            side_effect=AssertionError("deprecated release started an engine"),
        ),
        pytest.raises(ReleaseError) as refused,
    ):
        run_benchmark_from_release(
            release_ref="0.2.0",
            split="test",
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=None,
            result_dir=str(tmp_path / "results"),
            check_images=False,
        )
    message = str(refused.value)
    assert "--release 0.2.1" in message
    assert "engine commit 543fcae713ea" in message
    assert not (tmp_path / "results").exists()


def test_timed_release_faults_cover_the_default_trial_budget() -> None:
    """Worker expiry must not invalidate a legitimate long benchmark trial."""
    from nika.problems.registry import get_problem_class
    from nika.run_config.schema import BenchmarkSettings

    timed_faults = {
        "sender_resource_contention",
        "receiver_resource_contention",
        "tcp_syn_flood_attack",
    }
    timeout = BenchmarkSettings.model_fields["case_timeout_sec"].default
    for split in ("dev", "test"):
        for row in load_release("0.2.0", split=split).cases:
            if row["problem"] in timed_faults:
                cls = get_problem_class(row["problem"])
                params = cls.Params.model_validate(row["inject"])
                assert params.duration > timeout, (split, row)


class TestManifestContracts:
    """Contract A: refuse versions and task files this NIKA cannot vouch for."""

    def _release_dir(self, tmp_path: Path, **fields) -> Path:
        release = freeze_release(
            version="mini",
            source_cases=_mini_cases_yaml(tmp_path / "cases_src.yaml"),
            out_dir=tmp_path / "releases" / "mini",
        )
        path = release.root / "RELEASE.yaml"
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest.update(fields)
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        return release.root

    def test_supported_versions_and_matching_hash_load(self, tmp_path: Path) -> None:
        import hashlib

        root = self._release_dir(tmp_path)
        digest = hashlib.sha256((root / "dev.yaml").read_bytes()).hexdigest()
        manifest = yaml.safe_load((root / "RELEASE.yaml").read_text(encoding="utf-8"))
        manifest["splits"]["dev"]["sha256"] = digest
        manifest["evaluation"] = {
            "max_trial_sec": 2400,
            "access": {"tools": ["*"], "node_roles": ["host"]},
            "submission_modes": ["structured"],
            "validity": {"max_harness_rate": 0.1},
        }
        (root / "RELEASE.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

        release = load_release_from_dir(root, split="dev")
        assert release.case_count == 1
        assert release.access.policy.node_roles == ["host"]
        assert release.max_trial_sec == 2400
        assert release.submission_modes == ("structured",)
        assert release.max_harness_rate == 0.1

    def test_undeclared_harness_rate_uses_default(self, tmp_path: Path) -> None:
        from nika.evaluator.validity import DEFAULT_MAX_HARNESS_RATE

        release = load_release_from_dir(self._release_dir(tmp_path), split="dev")
        assert release.max_harness_rate == DEFAULT_MAX_HARNESS_RATE

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            (
                {"engine": {"tag": "v9.0.0", "api": {"version": 99}}},
                "Engine API version 99",
            ),
            ({"engine": {"tag": "v9.0.0"}}, "engine.api.version must be"),
            ({"evaluation": {"access": {"hosts": ["*"]}}}, "evaluation.access"),
            ({"evaluation": {"max_trial_sec": 0}}, "evaluation.max_trial_sec"),
            ({"evaluation": {"submission_modes": ["free"]}}, "submission_modes"),
            (
                {"evaluation": {"validity": {"max_harness_rate": 1.5}}},
                "max_harness_rate",
            ),
            ({"evaluation": {"validity": {"min_steps": 1}}}, "evaluation.validity"),
        ],
    )
    def test_unsupported_contract_version_is_refused(
        self, tmp_path: Path, fields: dict, message: str
    ) -> None:
        root = self._release_dir(tmp_path, **fields)
        with pytest.raises(ReleaseError, match=message):
            load_release_from_dir(root, split="dev")

    def test_drifted_task_file_is_refused(self, tmp_path: Path) -> None:
        root = self._release_dir(tmp_path)
        manifest = yaml.safe_load((root / "RELEASE.yaml").read_text(encoding="utf-8"))
        manifest["splits"]["dev"]["sha256"] = "0" * 64
        (root / "RELEASE.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

        with pytest.raises(ReleaseError, match="does not match the sha256"):
            load_release_from_dir(root, split="dev")

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"api_versions": [99]}, "engine API versions"),
            ({"release_version": "9.9.9"}, "not nika-bench@mini"),
            ({"task_file_sha256": {"dev.yaml": "0" * 64}}, "does not match"),
        ],
    )
    def test_mismatched_engine_is_refused(
        self, tmp_path: Path, change: dict, message: str
    ) -> None:
        import hashlib

        from nika.benchmark_engine.protocol import EngineDescription

        root = self._release_dir(tmp_path)
        digest = hashlib.sha256((root / "dev.yaml").read_bytes()).hexdigest()
        manifest = yaml.safe_load((root / "RELEASE.yaml").read_text(encoding="utf-8"))
        manifest["splits"]["dev"]["sha256"] = digest
        (root / "RELEASE.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        release = load_release_from_dir(root, split="dev")
        fields = {
            "api_versions": [1],
            "release_id": release.id,
            "release_version": release.version,
            "task_file_sha256": {"dev.yaml": digest},
        }

        verify_engine(release, EngineDescription(**fields))
        with pytest.raises(ReleaseError, match=message):
            verify_engine(release, EngineDescription(**{**fields, **change}))

    def test_pinned_engine_release_does_not_run_in_process(
        self, tmp_path: Path
    ) -> None:
        from nika.benchmark_engine.container import EngineContainerError

        root = self._release_dir(
            tmp_path,
            engine={"tag": "v9.0.0", "api": {"version": 1}},
        )
        release = load_release_from_dir(root, split="dev")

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
        self, tmp_path: Path, evaluation: dict, settings: dict, message: str
    ) -> None:
        from nika.benchmark_engine.protocol import AccessPolicy, AgentAccess
        from nika.run_config.schema import AgentSubmissionSettings
        from nika.workflows.benchmark.release import check_run_settings

        release = load_release_from_dir(
            self._release_dir(tmp_path, evaluation=evaluation), split="dev"
        )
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
                "nika.utils.agent_config.resolve_agent_timeout",
                return_value=settings.get("timeout", 600),
            ),
            patch(
                "nika.utils.agent_config.resolve_submission_settings",
                return_value=submission,
            ),
        ):
            if "mode" in settings:
                # Host-run agents choose no submission mode.
                check_run_settings(release, agent_type="oracle")
            with pytest.raises(ReleaseError, match=message):
                check_run_settings(release, agent_type="byo.langgraph")

    def test_host_run_agents_are_refused_for_a_lab_host_engine(
        self, tmp_path: Path
    ) -> None:
        """mock and oracle need the trial's session, which a lab host keeps."""
        from nika.workflows.benchmark.release import check_run_settings

        release = load_release_from_dir(self._release_dir(tmp_path), split="dev")
        release.manifest["engine"] = {"tag": "abc123", "api": {"version": 1}}
        with patch("nika.remote.config.is_remote_enabled", return_value=True):
            with pytest.raises(ReleaseError, match="without NIKA Remote"):
                check_run_settings(release, agent_type="oracle")
            check_run_settings(release, agent_type="byo.langgraph")
        check_run_settings(release, agent_type="oracle")


class TestFreezeRelease:
    def test_freeze_writes_versioned_manifest(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        assert release.scoring["id"] == "rule-based"
        assert release.cases[0]["root_causes"]
        assert release.version == "mini"
        assert release.case_count == 1
        manifest = yaml.safe_load(
            (release.root / "RELEASE.yaml").read_text(encoding="utf-8")
        )
        assert "benchmark_digest" not in manifest
        assert "scenario_problem_pin" not in manifest
        assert "cases_sha256" not in manifest["splits"]["dev"]
        assert manifest["splits"]["dev"]["case_count"] == 1

    def test_semantic_context_overlap_is_rejected(self) -> None:
        base = {
            "scenario": "dc_clos",
            "topo_size": "s",
            "problem": "link_down",
        }
        dev = [{**base, "inject": {"host_name": "pc_0_0", "intf_name": "eth0"}}]
        test = [{**base, "inject": {"host_name": "pc_0_1", "intf_name": "eth0"}}]
        with pytest.raises(ReleaseError, match="semantic isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    @pytest.mark.parametrize("explicit_defaults", [False, True])
    def test_network_reuse_with_different_failures_is_rejected(
        self, explicit_defaults
    ) -> None:
        dev = [
            {"scenario": "dc_clos", "topo_size": size, "problem": problem}
            for size, problem in (("s", "link_down"), ("m", "dns_record_error"))
        ]
        test = [
            {
                "scenario": "dc_clos",
                "topo_size": size,
                "problem": problem,
                **(
                    {"backend": "kathara", "device_profile": "frr"}
                    if explicit_defaults
                    else {}
                ),
            }
            for size, problem in (("m", "link_down"), ("s", "dns_record_error"))
        ]
        with pytest.raises(ReleaseError, match="network isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        # Published editions retain the rules under which they were frozen.
        verify_dev_test_isolation(
            dev_cases=dev, test_cases=test, require_unseen_networks=False
        )

    @pytest.mark.parametrize("scenario", ["isp_abilene", "isp_abilene_ebgp_rtbh"])
    def test_isp_graph_cannot_cross_splits_via_another_protocol_or_vendor(
        self, scenario
    ):
        dev = [{"scenario": "isp_abilene", "problem": "link_down", "igp": "ospf"}]
        test = [
            {
                "scenario": scenario,
                "problem": "link_down",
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
        dev = [
            {
                "scenario": scenario,
                "problem": "link_down",
                "inject": {"host_name": "worker1", "intf_name": "eth0"},
                "root_causes": [
                    {
                        "fault_type": "link_down",
                        "resource": {
                            "kind": "interface",
                            "node": "worker1",
                            "name": "eth0",
                        },
                    }
                ],
            }
        ]
        test = [
            {
                "scenario": scenario,
                "problem": "link_down",
                "inject": {"host_name": "worker2", "intf_name": "eth0"},
                "root_causes": [
                    {
                        "fault_type": "link_down",
                        "resource": {
                            "kind": "interface",
                            "node": "worker2",
                            "name": "eth0",
                        },
                    }
                ],
            }
        ]
        verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[0]["root_causes"] = dev[0]["root_causes"]
        with pytest.raises(ReleaseError, match="network isolation"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[0].pop("root_causes")
        with pytest.raises(ReleaseError, match="requires resolved root_causes"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    def test_multi_fault_tasks_compare_individual_taxonomy(self):
        dev = [
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "problem": "link_down+dns_record_error",
            }
        ]
        test = [
            {"scenario": "dc_clos", "topo_size": "m", "problem": problem}
            for problem in ("link_down", "dns_record_error")
        ]
        verify_dev_test_isolation(dev_cases=dev, test_cases=test)
        test[1]["problem"] = "bgp_acl_block"
        with pytest.raises(ReleaseError, match="problem sets differ"):
            verify_dev_test_isolation(dev_cases=dev, test_cases=test)

    def test_freeze_rejects_shared_network_before_writing_release(self, tmp_path):
        for split, assignments in (
            ("dev", (("s", "link_down"), ("m", "dns_record_error"))),
            ("test", (("m", "link_down"), ("s", "dns_record_error"))),
        ):
            rows = [
                {
                    "scenario": "dc_clos",
                    "topo_size": size,
                    "problem": problem,
                    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
                }
                for size, problem in assignments
            ]
            (tmp_path / f"{split}.yaml").write_text(yaml.safe_dump({"cases": rows}))
        destination = tmp_path / "candidate-release"
        with pytest.raises(ReleaseError, match="network isolation"):
            freeze_split_release(
                version="candidate", source_dir=tmp_path, out_dir=destination
            )
        assert not destination.exists()

    def test_preflight_missing_scenario(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        with patch(
            "nika.workflows.benchmark.release.list_all_net_envs",
            return_value={},
        ):
            with pytest.raises(ReleaseError, match="Missing scenarios"):
                preflight_release(release, check_images=False)

    def test_preflight_missing_problem(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        with patch(
            "nika.workflows.benchmark.release.list_avail_problem_instances",
            return_value={},
        ):
            with pytest.raises(ReleaseError, match="Missing problems"):
                preflight_release(release, check_images=False)

    def test_preflight_ensures_images(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        with patch(
            "nika.workflows.benchmark.release.ensure_nika_docker_images",
        ) as ensure:
            preflight_release(release, check_images=True)
            ensure.assert_called_once()
            assert ensure.call_args.args[0] == list(
                release.images.get("required") or []
            )

    def test_preflight_image_ensure_failure(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        with patch(
            "nika.workflows.benchmark.release.ensure_nika_docker_images",
            side_effect=RuntimeError("boom"),
        ):
            with pytest.raises(ReleaseError, match="Required Docker images"):
                preflight_release(release, check_images=True)


class TestReleaseRunMetadata:
    def test_run_from_release_writes_job_metadata(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        result_dir = tmp_path / "results"
        runs_dir = tmp_path / "benchmark_runs"
        written: dict[str, dict] = {}

        def _capture_written(*_args, **_kwargs) -> list[str]:
            # Run config and progress exist (post-confirm) before trials start.
            job_doc = json.loads((result_dir / JOB_FILENAME).read_text("utf-8"))
            progress_doc = runs_dir / f"{job_doc['run_id']}.json"
            written["progress"] = json.loads(progress_doc.read_text("utf-8"))
            return []

        with (
            patch(
                "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
            ),
            patch(
                "nika.workflows.benchmark.release.verify_local_release_tasks",
                return_value=None,
            ),
            patch(
                "nika.workflows.benchmark.run._run_trials_batch",
                side_effect=_capture_written,
            ) as run_trials,
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                runs_dir,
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
                case_timeout=2400,
                check_images=False,
                release=release,
            )

        job_path = result_dir / JOB_FILENAME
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
        assert job["run_id"] == job["job_id"]
        assert job["scoring"]["id"] == "rule-based"
        assert "nika_git_commit" in job
        assert job["official"] is True
        assert (result_dir / "RELEASE.lock.json").is_file()
        assert run_trials.called

        progress = written["progress"]
        assert progress["status"] == "running"
        assert progress["total_trials"] == 3
        assert progress["pending_trials"] == 3
        assert progress["result_dir"] == str(result_dir.resolve())
        assert progress["agent_type"] == "mock"
        assert progress["model"] == "mock-v1"

    def test_custom_timeout_forwarded(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
        release = freeze_release(
            version="mini",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini",
        )
        result_dir = tmp_path / "results"
        with (
            patch(
                "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
            ),
            patch("nika.workflows.benchmark.release.verify_local_release_tasks"),
            patch(
                "nika.workflows.benchmark.run._run_trials_batch", return_value=[]
            ) as run_trials,
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                tmp_path / "benchmark_runs",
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
                case_timeout=60,
                check_images=False,
                release=release,
            )
        job = json.loads((result_dir / JOB_FILENAME).read_text(encoding="utf-8"))
        assert job["case_timeout_sec"] == 60
        assert job["official"] is True
        assert run_trials.called
        assert run_trials.call_args.kwargs["case_timeout"] == 60
        assert "run_judge" not in run_trials.call_args.kwargs


@pytest.mark.parametrize(
    "error", [OSError("copy failed"), KeyboardInterrupt("copy failed")]
)
def test_split_freeze_cleans_its_staging_on_copy_failure(tmp_path, error):
    from unittest.mock import patch

    source = tmp_path / "source"
    source.mkdir()
    for split in ("dev", "test"):
        (source / f"{split}.yaml").write_text("cases: []")
    with (
        patch("nika.workflows.benchmark.release._validate_release_splits"),
        patch("nika.workflows.benchmark.release.load_benchmark_yaml", return_value=[]),
        patch("nika.workflows.benchmark.release.shutil.copy2", side_effect=error),
    ):
        with pytest.raises(type(error), match="copy failed"):
            freeze_split_release(
                version="9.8.7", source_dir=source, out_dir=tmp_path / "release"
            )
    assert list(tmp_path.iterdir()) == [source]
