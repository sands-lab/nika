from __future__ import annotations

import pytest

from nika.failures.rca.inventory import load_offline_net_env
from nika.net_env.base import NetworkEnvBase
from nika.net_env.contract import ValidationContract, ValidationReport
from nika.validation.batfish.snapshot import normalize_frr_for_batfish
from nika.validation.static import run_static_validation

pytestmark = pytest.mark.unit


def _contract(scenario: str) -> ValidationContract:
    return ValidationContract(
        contract_id=f"{scenario}.baseline",
        scenario=scenario,
        design_source={},
        intents=(),
    )


def test_unsupported_environment_skips_static_validation(tmp_path) -> None:
    reports = run_static_validation(
        net_env=NetworkEnvBase(backend="containerlab"),
        contract=_contract("isp_abilene"),
        artifact_dir=tmp_path,
    )
    assert reports == {}
    assert list(tmp_path.iterdir()) == []


def test_supported_environment_uses_internal_batfish_defaults(
    tmp_path, monkeypatch
) -> None:
    import nika.validation.static as workflow

    service_calls = []
    verifier_calls = []
    env = load_offline_net_env("isp_abilene", igp="ospf", bgp_mode="none")

    def fake_service(*, host, port):
        service_calls.append((host, port))

    class FakeVerifier:
        name = "batfish"
        supported_properties = frozenset()

        def __init__(self, *, host, port):
            verifier_calls.append((host, port))

        def verify(self, contract, received_snapshot):
            assert received_snapshot.snapshot_id == contract.contract_id
            assert received_snapshot.metadata["router_count"] == len(env.plan.nodes)
            assert (received_snapshot.path / "configs/atlang.cfg").is_file()
            return ValidationReport.from_results(contract, self.name, ())

    monkeypatch.setattr(workflow, "ensure_batfish_service", fake_service)
    monkeypatch.setattr(workflow, "BatfishVerifier", FakeVerifier)

    reports = run_static_validation(
        net_env=env,
        contract=_contract("isp_abilene"),
        artifact_dir=tmp_path,
    )

    assert service_calls == [("127.0.0.1", 9996)]
    assert verifier_calls == [("127.0.0.1", 9996)]
    assert reports["batfish"].status == "passed"
    assert (tmp_path / "batfish-validation.json").is_file()


def test_committed_isp_snapshot_preserves_passive_interfaces_and_rov(tmp_path):
    env = load_offline_net_env("isp_abilene_ebgp_rpki")
    snapshot = env.batfish_snapshot(env.get_validation_contract(), tmp_path)
    assert snapshot.metadata["rpki_model"]
    for name, config in env.deployment_configs.items():
        rendered = (snapshot.path / "configs" / f"{name}.cfg").read_text()
        assert "ip ospf passive" not in rendered
        assert "address-family ipv4\n" not in rendered
        if "ip ospf passive" in config:
            assert "passive-interface " in rendered
        if "match rpki invalid" in config:
            assert "match rpki invalid" not in rendered
            assert "match as-path NIKA-ROV-" in rendered


def test_fault_snapshot_requires_observed_configs_from_every_router(tmp_path):
    env = load_offline_net_env("isp_abilene", igp="ospf", bgp_mode="none")
    contract = _contract("isp_abilene")
    observed = dict(env.deployment_configs)
    observed["atlang"] += "\n! changed since startup\n"

    class Runtime:
        def exec(self, node, command):
            assert command == "cat /etc/frr/frr.conf"
            return observed[node]

    snapshot = env.batfish_snapshot(contract, tmp_path, runtime=Runtime())
    # Saved FRR files are rewritten into the forms Batfish parses.
    for node, text in observed.items():
        expected = normalize_frr_for_batfish(text)
        assert (snapshot.path / f"configs/{node}.cfg").read_text().endswith(expected)
    observed["atlang"] = "[TIMEOUT]"
    assert (
        env.batfish_snapshot(contract, tmp_path / "partial", runtime=Runtime()) is None
    )
