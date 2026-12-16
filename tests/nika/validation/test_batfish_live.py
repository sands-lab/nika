from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from nika.execution.env_start import start_net_env
from nika.execution.session_close import close_session
from nika.net_env.contract import ValidationReport
from nika.net_env.isp.kathara.lab import Isp
from nika.validation.batfish.snapshot import build_isp_snapshot
from nika.validation.batfish.verifier import BatfishVerifier

pytestmark = [
    pytest.mark.integration,
    pytest.mark.live,
    pytest.mark.usefixtures("docker_daemon"),
]


def _verify(
    verifier: BatfishVerifier,
    env: Isp,
    root: Path,
    configs: dict[str, str] | None = None,
):
    snapshot = build_isp_snapshot(
        root=root,
        contract=env.validation_contract,
        plan=env.plan,
        traffic=env.traffic,
        deployment_configs=configs or env.deployment_configs,
    )
    return verifier.verify(env.validation_contract, snapshot)


def test_routing_workflow_rejects_unsupported_required_analysis(
    tmp_path, batfish_verifier
):
    from nika.workflows.validation.scenario import validate_scenario_design
    from nika.workflows.validation.scenario_spec import ScenarioExperiment

    env = Isp(topo="abilene", igp="ospf", bgp_mode="none")
    # The RPKI design marker declares semantics outside this snapshot's
    # model. The report may retain partial observations, but is not acceptance.
    contract = env.validation_contract.model_copy(
        update={
            "contract_id": "unsupported-model.routing-workflow",
            "design_source": {"rpki": True},
            "intents": tuple(
                i
                for i in env.validation_contract.intents
                if i.property == "reachability" and i.level == "required"
            ),
        }
    )
    spec = ScenarioExperiment(
        scenario="isp_abilene",
        deployment={"igp": "ospf", "bgp_mode": "none"},
        healthy=contract,
        incidents=(),
    )
    # A failed rerun must replace the acceptance of an earlier candidate.
    (tmp_path / "summary.json").write_text(
        '{"status": "passed", "validation_scope": "static-and-runtime"}\n'
    )
    with pytest.raises(RuntimeError, match="Requirements did not pass"):
        validate_scenario_design(spec, tmp_path, batfish_verifier=batfish_verifier)
    report = ValidationReport.model_validate_json(
        (tmp_path / "static-healthy.json").read_text()
    )
    assert any(row.status == "unsupported" for row in report.results)
    assert not (tmp_path / "summary.json").exists()


def test_live_batfish_node_name_with_reserved_location_prefix(
    tmp_path, batfish_verifier, isp_catalog
):
    from nika.workflows.validation.benchmark_routing import (
        build_benchmark_isp_experiment,
    )

    env = Isp(topo="istar", igp="ospf", bgp_mode="none")
    profile = deepcopy(isp_catalog["isp_istar--isis--none--kathara"])
    profile["deployment"]["igp"] = "ospf"
    original = build_benchmark_isp_experiment(profile).healthy
    intent = next(
        i
        for i in original.intents
        if i.property == "reachability" and i.source.name.startswith("internet")
    )
    contract = original.model_copy(update={"intents": (intent,)})
    snapshot = build_isp_snapshot(
        root=tmp_path,
        contract=contract,
        plan=env.plan,
        traffic=env.traffic,
        deployment_configs=env.deployment_configs,
    )
    report = batfish_verifier.verify(contract, snapshot)
    assert report.status == "passed"
    assert report.results[0].status == "passed"


def test_live_batfish_ospf_healthy_and_area_mutation(
    tmp_path, batfish_verifier
) -> None:
    env = Isp(topo="abilene", igp="ospf", bgp_mode="none")
    healthy = _verify(batfish_verifier, env, tmp_path / "healthy")
    assert healthy.status == "passed"

    intent = next(
        item
        for item in env.validation_contract.intents
        if item.id.startswith("adj.ospf")
    )
    assert intent.adjacency is not None
    adjacency = intent.adjacency
    configs = dict(env.deployment_configs)
    interface = next(
        iface.name
        for node in env.plan.nodes
        if node.device_name == adjacency.local_node
        for iface in node.interfaces
        if iface.address == adjacency.local_address
    )
    configs[adjacency.local_node] = _replace_ospf_setting(
        configs[adjacency.local_node], "area", {interface: "0.0.0.1"}
    )
    mutated = _verify(batfish_verifier, env, tmp_path / "area-mismatch", configs)
    result = next(row for row in mutated.results if row.intent == intent.id)
    assert result.status == "failed"
    assert result.evidence["violations"][0]["Session_Status"] == "AREA_MISMATCH"

    reachability = next(
        item
        for item in env.validation_contract.intents
        if item.property == "reachability"
    )
    assert reachability.source is not None and reachability.source.node is not None
    source_node = next(
        node for node in env.plan.nodes if node.device_name == reachability.source.node
    )
    configs = dict(env.deployment_configs)
    for interface in source_node.interfaces:
        if not interface.passive:
            configs[source_node.device_name] = configs[source_node.device_name].replace(
                f" ip address {interface.address}/{interface.prefixlen}\n", "", 1
            )
    reachability_report = _verify(
        batfish_verifier, env, tmp_path / "reachability-broken", configs
    )
    reachability_result = next(
        row for row in reachability_report.results if row.intent == reachability.id
    )
    assert reachability_result.status == "failed"
    assert "NO_ROUTE" in str(reachability_result.evidence["violations"])

    isolation = next(
        item for item in env.validation_contract.intents if item.property == "isolation"
    )
    assert isolation.source is not None and isolation.source.node is not None
    configs = dict(env.deployment_configs)
    configs[isolation.source.node] = configs[isolation.source.node].replace(
        "interface lo\n", "interface lo\n ip address 192.0.2.1/24\n", 1
    )
    isolation_report = _verify(
        batfish_verifier, env, tmp_path / "isolation-broken", configs
    )
    isolation_result = next(
        row for row in isolation_report.results if row.intent == isolation.id
    )
    assert isolation_result.status == "failed"
    assert "ACCEPTED" in str(isolation_result.evidence["violations"])

    waypoint = next(
        item for item in env.validation_contract.intents if item.property == "waypoint"
    )
    selected_edges = {
        frozenset(pair)
        for pair in (
            ("atlam5", "atlang"),
            ("atlang", "iplsng"),
            ("iplsng", "chinng"),
            ("chinng", "nycmng"),
            ("nycmng", "washng"),
        )
    }
    interface_costs = {node.device_name: {} for node in env.plan.nodes}
    for link in env.plan.links:
        cost = (
            1
            if frozenset((link.endpoint_a, link.endpoint_b)) in selected_edges
            else 1000
        )
        interface_costs[link.endpoint_a][link.iface_a] = cost
        interface_costs[link.endpoint_b][link.iface_b] = cost
    configs = {
        device: _replace_ospf_setting(content, "cost", interface_costs[device])
        for device, content in env.deployment_configs.items()
    }
    waypoint_report = _verify(
        batfish_verifier, env, tmp_path / "waypoint-broken", configs
    )
    waypoint_result = next(
        row for row in waypoint_report.results if row.intent == waypoint.id
    )
    assert waypoint_result.status == "failed"
    assert "chinng" in str(waypoint_result.evidence["violations"])


def test_live_batfish_bgp_baseline_and_remote_as_mutation(
    tmp_path, batfish_verifier
) -> None:
    env = Isp(topo="abilene", igp="ospf", bgp_mode="ebgp")
    assert env.bgp_plan is not None
    healthy = _verify(batfish_verifier, env, tmp_path / "healthy-ebgp")
    assert healthy.status == "passed"
    assert all(result.status == "passed" for result in healthy.results)
    forwarding_loops = next(
        check for check in healthy.sanity if check.check == "forwarding_loops"
    )
    assert forwarding_loops.status == "passed"
    session = next(
        item for item in env.bgp_plan.sessions if item.session_type == "ebgp"
    )
    intent = next(
        item
        for item in env.validation_contract.intents
        if item.adjacency is not None
        and item.adjacency.protocol == "bgp"
        and item.adjacency.local_node == session.local_device
        and item.adjacency.remote_address == session.remote_ip
    )
    configs = dict(env.deployment_configs)
    needle = f"neighbor {session.remote_ip} remote-as {session.remote_asn}"
    configs[session.local_device] = configs[session.local_device].replace(
        needle,
        f"neighbor {session.remote_ip} remote-as {session.remote_asn + 100}",
        1,
    )
    report = _verify(batfish_verifier, env, tmp_path / "remote-as-mismatch", configs)
    result = next(row for row in report.results if row.intent == intent.id)
    assert result.status == "failed"
    assert result.evidence["violations"][0]["Configured_Status"] == "HALF_OPEN"


def test_live_batfish_rpki_profile_marks_flow_modeling_unsupported(
    tmp_path, batfish_verifier
) -> None:
    env = Isp(topo="abilene", igp="ospf", bgp_mode="ebgp", rpki=True)
    report = _verify(batfish_verifier, env, tmp_path / "rpki")
    flow_results = [
        result
        for result, intent in zip(
            report.results, env.validation_contract.intents, strict=True
        )
        if intent.property != "adjacency"
    ]
    adjacency_results = [
        result
        for result, intent in zip(
            report.results, env.validation_contract.intents, strict=True
        )
        if intent.property == "adjacency"
    ]
    assert flow_results
    assert all(result.status == "unsupported" for result in flow_results)
    assert all(result.status == "passed" for result in adjacency_results)
    forwarding_loops = next(
        check for check in report.sanity if check.check == "forwarding_loops"
    )
    assert forwarding_loops.status == "passed"


@pytest.fixture
def full_runtime_validation():
    """Only full verification produces a report for every contract intent."""
    from nika.run_config.loader import get_run_config, use_run_config

    config = get_run_config().model_copy(deep=True)
    config.nika.runtime_validation.depth = "full"
    with use_run_config(config):
        yield


@pytest.mark.usefixtures("full_runtime_validation")
def test_kathara_ospf_static_then_runtime_pipeline(
    tmp_path, batfish_service, monkeypatch
) -> None:
    name, port = batfish_service
    monkeypatch.setattr("nika.validation.batfish.service.BATFISH_CONTAINER_NAME", name)
    monkeypatch.setattr("nika.validation.static._BATFISH_PORT", port)
    session_id = None
    try:
        session_id = start_net_env(
            "isp_pdh",
            None,
            igp="ospf",
            bgp_mode="none",
            result_dir=str(tmp_path),
            session_tag="batfish-live",
            static_validation=True,
        )
        from nika.utils.session_store import SessionStore

        row = SessionStore().get_session(session_id)
        artifact_dir = Path(row["session_dir"])
        static_report = ValidationReport.load(artifact_dir / row["validation_batfish"])
        runtime_report = ValidationReport.load(artifact_dir / row["validation_results"])
        assert static_report.status == "passed"
        assert runtime_report.status == "passed"
        assert {result.intent for result in static_report.results} == {
            result.intent for result in runtime_report.results
        }
    finally:
        if session_id is not None:
            close_session(session_id=session_id)


@pytest.mark.usefixtures("full_runtime_validation")
def test_kathara_ospf_static_validation_is_opt_in(tmp_path) -> None:
    session_id = None
    try:
        session_id = start_net_env(
            "isp_pdh",
            None,
            igp="ospf",
            bgp_mode="none",
            result_dir=str(tmp_path),
            session_tag="runtime-live",
        )
        from nika.utils.session_store import SessionStore

        row = SessionStore().get_session(session_id)
        artifact_dir = Path(row["session_dir"])
        runtime_report = ValidationReport.load(artifact_dir / row["validation_results"])
        assert runtime_report.status == "passed"
        assert "validation_batfish" not in row
        assert not (artifact_dir / "batfish-validation.json").exists()
        assert not (artifact_dir / "batfish-snapshot").exists()
    finally:
        if session_id is not None:
            close_session(session_id=session_id)


@pytest.mark.parametrize(
    "deployment",
    [
        {"scenario": "min3clos"},
        {"scenario": "isp_abilene", "igp": "ospf", "bgp_mode": "ebgp"},
        {"scenario": "isp_abilene", "igp": "isis", "bgp_mode": "ibgp_rr"},
    ],
    ids=lambda d: "-".join(d.values()),
)
def test_sonic_snapshot_accepts_design_and_rejects_disabled_port(
    deployment, tmp_path, batfish_verifier
):
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.validation.batfish.sonic import build_sonic_snapshot

    options = dict(deployment)
    env = get_net_env_instance(
        options.pop("scenario"),
        backend="containerlab",
        device_profile="sonic",
        **options,
    )
    contract = env.get_validation_contract()
    healthy = batfish_verifier.verify(
        contract, build_sonic_snapshot(env, contract, tmp_path / "healthy")
    )
    assert healthy.status == "passed", healthy.model_dump_json(indent=2)

    router = min(env.sonic_routers)
    port = next(iter(env.sonic_routers[router].ports))
    broken = batfish_verifier.verify(
        contract,
        build_sonic_snapshot(
            env, contract, tmp_path / "broken", shutdown=[(router, port)]
        ),
    )
    assert broken.status == "failed"
    assert any(row.status == "failed" for row in broken.results)


def _replace_ospf_setting(
    content: str, setting: str, values: dict[str, int | str]
) -> str:
    pending = values.copy()
    current_interface = None
    output: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.startswith("interface "):
            current_interface = line.split()[1]
        if (
            line.strip().startswith(f"ip ospf {setting} ")
            and current_interface in pending
        ):
            line = f" ip ospf {setting} {pending.pop(current_interface)}\n"
        output.append(line)
    assert not pending, f"Missing OSPF {setting} on {list(pending)}"
    return "".join(output)
