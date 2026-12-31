from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from nika.runtime.factory import resolve_backend, runtime_for_session
from nika.utils.session import Session
from nika.utils.session_store import SessionStore

pytestmark = pytest.mark.unit


class BackendResolveTest:
    @pytest.fixture(autouse=True)
    def _no_sbx_image_pull(self, monkeypatch) -> None:
        # start_net_env prepares sandbox templates before deploy; these tests
        # mock the net env, so keep them off Docker regardless of leaked config.
        monkeypatch.setattr(
            "nika.agents.sandbox.backend.prepare_configured_sandbox_templates",
            lambda: [],
        )

    @pytest.mark.parametrize(
        ("meta", "backend"),
        [
            (
                {
                    "scenario_name": "simple_bgp",
                    "scenario_params": {"lab_name": "simple_bgp__abc123"},
                },
                "kathara",
            ),
            ({"backend": "containerlab", "scenario_params": {}}, "containerlab"),
            ({"scenario_params": {"backend": "containerlab"}}, "containerlab"),
            (
                {
                    "scenario_name": "min3clos",
                    "scenario_params": {"lab_name": "min3clos__abc123"},
                },
                "containerlab",
            ),
        ],
    )
    def test_backend_from_session(self, meta, backend):
        assert resolve_backend(meta) == backend

    def test_init_session_persists_backend_fields(self, tmp_path):
        results_root = tmp_path / "results"
        sessions_dir = tmp_path / "runtime" / "sessions"
        db_path = tmp_path / "runtime" / "sessions.db"
        store = SessionStore(sessions_dir=sessions_dir, db_path=db_path)
        session = Session()
        session.store = store
        session.init_session(
            session_id="20260706-120000-abc123",
            scenario_name="min3clos",
            lab_name="min3clos__tag",
            scenario_topo_size=None,
            scenario_params={
                "lab_name": "min3clos__tag",
                "backend": "containerlab",
            },
            result_dir=results_root,
            backend="containerlab",
            topology_file="/tmp/topo.clab.yml",
            runtime_workdir="/tmp/runtime/clab",
        )
        stored = store.get_session("20260706-120000-abc123")

        assert stored["backend"] == "containerlab"

        assert stored["topology_file"] == "/tmp/topo.clab.yml"

        assert stored["runtime_workdir"] == "/tmp/runtime/clab"
        run_path = results_root / "20260706-120000-abc123" / "run.json"
        run_meta = json.loads(run_path.read_text(encoding="utf-8"))

        assert run_meta["backend"] == "containerlab"

    def test_runtime_for_session_containerlab_requires_topology(self) -> None:
        with pytest.raises(ValueError):
            runtime_for_session(
                {
                    "backend": "containerlab",
                    "lab_name": "min3clos__x",
                    "scenario_name": "min3clos",
                }
            )

    @pytest.mark.parametrize(
        ("scenario", "options", "backend"),
        [
            ("min3clos", {}, "containerlab"),
            ("isp_abilene", {}, "kathara"),
            ("isp_abilene", {"backend": "containerlab"}, "containerlab"),
        ],
    )
    def test_start_records_the_deployed_backend(
        self, tmp_path, scenario, options, backend
    ):
        from nika.execution.env_start import start_net_env

        with (
            patch("nika.execution.env_start.get_net_env_instance") as build,
            patch("nika.execution.env_start.verify_lab_with_retry", return_value=None),
            patch("nika.execution.env_start.Session") as sessions,
        ):
            build.return_value.lab_exists.return_value = True
            build.return_value.name = f"{scenario}__tag"
            sessions.return_value.session_dir = str(tmp_path / "session")
            start_net_env(scenario, None, **options)

        deployed = build.call_args.kwargs
        registered = sessions.return_value.init_session.call_args.kwargs
        assert deployed["backend"] == registered["backend"] == backend
        if scenario == "isp_abilene":
            assert "topo_size" not in deployed
            assert registered["scenario_topo_size"] == "s"

    @patch("Kathara.manager.Kathara.Kathara.get_instance", new=object)
    def test_runtime_for_fixed_isp_session_ignores_sampling_identity(self) -> None:
        runtime = runtime_for_session(
            {
                "backend": "kathara",
                "lab_name": "isp_abilene__saved",
                "scenario_name": "isp_abilene",
                "scenario_params": {
                    "backend": "kathara",
                    "lab_name": "isp_abilene__saved",
                    "topo_size": "s",
                    "topo": "abilene",
                    "igp": "ospf",
                    "bgp_mode": "ebgp",
                    "device_profile": "frr",
                },
            }
        )

        assert runtime._net_env.scenario_id == "isp_abilene"
        assert runtime._net_env.name == "isp_abilene__saved"
