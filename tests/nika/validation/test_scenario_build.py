"""Saved scenario constructions deploy through the existing session lifecycle."""

import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.workflows.validation.scenario_build import (
    configuration_manifest,
    load_scenario_build,
    save_candidate_configs,
    validation_session,
)
from nika.workflows.validation.scenario_spec import ScenarioExperiment

SPECIMENS = Path(__file__).resolve().parents[2] / "fixtures/scenario_validation"


def _save_build(directory, specimen, env, configs, **metadata):
    spec = ScenarioExperiment.model_validate_json(
        (SPECIMENS / f"{specimen}.json").read_text()
    )
    (directory / "original-spec.json").write_text(spec.model_dump_json())
    (directory / "routing-parameters.json").write_text("{}")
    candidates = save_candidate_configs(directory / "candidate-configs", env, configs)
    configuration = configuration_manifest(directory, spec, candidates)
    (directory / "summary.json").write_text(
        json.dumps({"status": "passed", "configuration": {**configuration, **metadata}})
    )


@pytest.mark.contract
def test_validation_closes_only_acquired_sessions(tmp_path):
    spec = ScenarioExperiment.model_validate_json(
        (SPECIMENS / "campus.json").read_text()
    )
    with (
        patch("nika.execution.env_start.start_net_env") as start,
        patch("nika.execution.session_close.close_session") as close,
        patch(
            "nika.utils.session.Session.load_running_session", side_effect=LookupError
        ),
    ):
        start.side_effect = FileExistsError
        with pytest.raises(FileExistsError), validation_session(spec, tmp_path):
            pytest.fail("entered a conflicting session")
        close.assert_not_called()

        start.side_effect = None
        with pytest.raises(LookupError), validation_session(spec, tmp_path):
            pytest.fail("entered a session that could not be loaded")
        close.assert_called_once_with(session_id=start.call_args.kwargs["session_id"])


@pytest.mark.contract
@pytest.mark.parametrize("status", ["failed", "unsupported", None])
def test_saved_build_requires_successful_validation(tmp_path, status):
    (tmp_path / "summary.json").write_text(json.dumps({"status": status}))
    with pytest.raises(ValueError, match="successful validation"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
def test_saved_completion_cannot_fall_back_to_default_parameters(tmp_path):
    env = get_net_env_instance("dc_clos", topo_size="s")
    _save_build(tmp_path, "clos", env, env.deployment_configs)
    (tmp_path / "routing-parameters.json").unlink()
    with pytest.raises(FileNotFoundError, match="routing-parameters.json"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
@pytest.mark.parametrize(
    "filename",
    ["original-spec.json", "routing-parameters.json", "candidate-configs/leaf_1.conf"],
)
def test_replay_rejects_changed_inputs(tmp_path, filename):
    env = get_net_env_instance("dc_clos", topo_size="s")
    _save_build(tmp_path, "clos", env, env.deployment_configs)
    path = tmp_path / filename
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match=f"{filename}.*Rebuild"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
def test_unsealed_build_requests_reconstruction(tmp_path):
    (tmp_path / "summary.json").write_text('{"status":"passed"}')
    (tmp_path / "original-spec.json").write_text((SPECIMENS / "clos.json").read_text())
    (tmp_path / "routing-parameters.json").write_text("{}")
    with pytest.raises(ValueError, match="checksums.*Rebuild"):
        load_scenario_build(tmp_path)


@pytest.mark.e2e
def test_saved_build_deploys_with_original_requirements(
    tmp_path, netcomplete_image, batfish_verifier
):
    import time

    from typer.testing import CliRunner

    from nika.cli.main import app
    from nika.execution.env_start import start_net_env
    from nika.execution.session_close import close_session
    from nika.net_env.isp.kathara.intents import verify_isp_contract
    from nika.net_env.verify import frr_bgp_established_peers
    from nika.runtime.factory import runtime_for_session
    from nika.utils.session import Session
    from nika.utils.session_store import SessionStore
    from nika.workflows.validation.scenario import validate_scenario_design
    from tests.benchmark.trial_helpers import kathara_lab_resources
    from tests.support.scenario_validation import assert_scenario_acceptance

    specimen = SPECIMENS / "clos.json"
    spec = ScenarioExperiment.model_validate_json(specimen.read_text())
    build = tmp_path / "construction"
    summary = validate_scenario_design(
        spec, build, image=netcomplete_image, batfish_verifier=batfish_verifier
    )
    assert_scenario_acceptance(spec, summary, build, runtime=False)
    kwargs = load_scenario_build(build)
    assert kwargs["routing_configs"] == {
        path.stem: path.read_text()
        for path in (build / "candidate-configs").glob("*.conf")
    }
    assert kwargs["routing_parameters"] == json.loads(
        (build / "routing-parameters.json").read_text()
    )
    session_id = f"routing-reuse-{uuid4().hex[:12]}"
    try:
        start_net_env(
            **kwargs, session_id=session_id, session_dir=str(tmp_path / "replay")
        )
        session = Session().load_running_session(session_id)
        backend = runtime_for_session(session)
        for contract in (spec.healthy, spec.runtime_requirements):
            if contract is None:
                continue
            deadline = time.monotonic() + spec.convergence_timeout_sec
            while True:
                report = verify_isp_contract(backend, contract=contract, plan=None)
                report.write(tmp_path / f"replayed-{contract.contract_id}.json")
                if all(result.status == "passed" for result in report.results):
                    break
                assert time.monotonic() < deadline, report.model_dump()
                time.sleep(3)
        adjacency = next(
            intent.adjacency
            for intent in spec.healthy.intents
            if intent.adjacency and intent.adjacency.protocol == "bgp"
        )
        inspected = CliRunner().invoke(
            app,
            [
                "exec",
                "--session_id",
                session_id,
                adjacency.local_node,
                "vtysh -c 'show bgp summary json'",
            ],
        )
        assert inspected.exit_code == 0, inspected.output
        (tmp_path / "replay-bgp-summary.txt").write_text(inspected.output)
        assert adjacency.remote_address in frr_bgp_established_peers(inspected.output)
        assert not (tmp_path / "replay/batfish-validation.json").exists()
    finally:
        close_session(session_id=session_id)
    assert session_id not in {
        item["session_id"] for item in SessionStore().list_running_sessions()
    }
    assert not kathara_lab_resources(session.lab_name)


@pytest.mark.contract
@pytest.mark.parametrize("metadata", [{}, {"generator": "netlab"}])
def test_saved_build_cannot_fall_back_to_local_renderer(tmp_path, metadata):
    env = get_net_env_instance("dc_clos", topo_size="s")
    _save_build(tmp_path, "clos", env, env.deployment_configs, **metadata)
    (tmp_path / "candidate-configs/leaf_1.conf").unlink()
    with pytest.raises(FileNotFoundError, match="missing candidate configurations"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
@pytest.mark.parametrize(
    "specimen,configuration",
    [
        ("enterprise", {}),
        ("enterprise-iosxr", {"generator": "netlab"}),
    ],
)
def test_prepared_build_replays_every_router_and_tunnel_script(
    tmp_path, monkeypatch, specimen, configuration
):
    from nika.net_env.native_routers import native_platform
    from nika.net_env.synthesis.configuration import apply_routing_configs
    from nika.net_env.synthesis.rendered import stored_configs

    spec = ScenarioExperiment.model_validate_json(
        (SPECIMENS / f"{specimen}.json").read_text()
    )
    env = get_net_env_instance(
        spec.scenario,
        topo_size=spec.topo_size,
        device_profile=spec.deployment.device_profile,
    )
    # Make every saved file distinguishable from the packaged defaults.
    configs = stored_configs(env)
    for name in configs:
        configs[name] += f"\n! candidate {name}\n"
    for name, modules in configs.scripts.items():
        modules["tunnel.wireguard"] += f"\n# candidate {name}\n"
    apply_routing_configs(env, configs)
    directory = tmp_path / "candidate-configs"
    directory.mkdir()
    (directory / "inspect.sh").write_text("wg show\n")
    _save_build(tmp_path, specimen, env, env.deployment_configs, **configuration)
    assert (directory / "inspect.sh").read_text() == "wg show\n"

    def disallow_generation(*args, **kwargs):
        pytest.fail("Prepared builds must not invoke netlab or packaged defaults")

    monkeypatch.setattr(
        "nika.net_env.synthesis.netlab_kathara.generate_kathara_configs",
        disallow_generation,
    )
    monkeypatch.setattr(
        "nika.net_env.synthesis.rendered.use_rendered_configs", disallow_generation
    )
    options = load_scenario_build(tmp_path)
    options.pop("static_validation")
    replay = get_net_env_instance(options.pop("scenario"), **options)
    assert replay.deployment_configs == configs
    for name, text in configs.items():
        path = "etc/frr/frr.conf"
        if name in replay.native_routers:
            path = native_platform(replay.native_routers[name]).validation.config_file
        assert replay.lab.machines[name].fs.readbytes(path.lstrip("/")) == text.encode()
    for name, modules in configs.scripts.items():
        for module, text in modules.items():
            path = f"etc/netlab/{module}.sh"
            assert replay.lab.machines[name].fs.readbytes(path) == text.encode()

    script = directory / "br1_edge.tunnel.wireguard.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(ValueError, match=r"br1_edge.*Rebuild"):
        load_scenario_build(tmp_path)
    script.unlink()
    with pytest.raises(FileNotFoundError, match=r"br1_edge.*Rebuild"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
def test_saved_native_routeros_config_keeps_the_boot_script(tmp_path):
    from nika.net_env.utils.routeros.common import CONFIG_FILE_PATH

    env = get_net_env_instance(
        "enterprise_branch", topo_size="s", device_profile="routeros"
    )
    configs = {
        name: machine.fs.readtext("etc/frr/frr.conf")
        for name, machine in env.lab.machines.items()
        if machine.fs and machine.fs.exists("etc/frr/frr.conf")
    }
    configs.update(env.deployment_configs)
    configs["br1_edge"] += "\n# saved policy\n"
    _save_build(tmp_path, "enterprise-routeros", env, configs)
    options = load_scenario_build(tmp_path)
    options.pop("static_validation")
    replay = get_net_env_instance(options.pop("scenario"), **options)
    path = CONFIG_FILE_PATH.lstrip("/")
    for name in replay.native_routers:
        original = env.lab.machines[name].fs.readtext(path)
        expected = original.replace(
            env.deployment_configs[name].rstrip(), configs[name].rstrip()
        )
        assert replay.lab.machines[name].fs.readtext(path) == expected
    assert "# saved policy" in replay.lab.machines["br1_edge"].fs.readtext(path)


@pytest.mark.contract
def test_static_sonic_analysis_cannot_replay_partial_router_inputs(tmp_path):
    env = get_net_env_instance(
        "min3clos", backend="containerlab", device_profile="sonic"
    )
    spec = ScenarioExperiment(
        scenario="min3clos",
        routing_model="sonic",
        deployment={"backend": "containerlab", "device_profile": "sonic"},
        healthy=env.get_validation_contract(),
        incidents=(),
    )
    (tmp_path / "original-spec.json").write_text(spec.model_dump_json())
    candidates = save_candidate_configs(
        tmp_path / "candidate-configs",
        env,
        {name: router.frr_conf for name, router in env.sonic_routers.items()},
    )
    summary = {
        "status": "passed",
        "configuration": configuration_manifest(tmp_path, spec, candidates),
    }
    (tmp_path / "summary.json").write_text(json.dumps(summary))
    with pytest.raises(ValueError, match="SONiC.*static analysis"):
        load_scenario_build(tmp_path)


@pytest.mark.contract
def test_invalid_script_leaves_previous_candidate_intact(tmp_path):
    env = get_net_env_instance("enterprise_branch", topo_size="s")
    (tmp_path / "previous.conf").write_text("previous")
    env.lab.machines["br1_edge"].fs.writetext("etc/netlab/tunnel.wireguard.sh", "")
    with pytest.raises(ValueError, match="br1_edge.tunnel.wireguard.sh"):
        save_candidate_configs(tmp_path, env, env.deployment_configs)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {
        "previous.conf": "previous"
    }
