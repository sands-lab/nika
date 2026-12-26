"""Docker integration tests for isp (real Kathara deploy).

Large SNDlib graphs (e.g. brain, ta2) need substantial Docker CPU/memory and
can take many minutes each. Tests run one topology at a time and use the
scenario's adaptive VERIFY_MAX_WAIT_SEC.

Also includes Containerlab representative smoke and sampled failure inject.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import yaml

from nika.execution.env_start import start_net_env
from nika.net_env.contract import (
    VALIDATION_CONTRACT_FILENAME,
    VALIDATION_RESULTS_FILENAME,
    ValidationContract,
    ValidationReport,
)
from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.inject_targets import (
    link_endpoint,
    originator_target,
)
from nika.net_env.isp.kathara.lab import Isp
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.routing.igp import IgpConfig, compile_routing_plan, igp_components
from nika.net_env.verify import build_lab_verify_result
from nika.release.catalog import (
    list_releases,
    load_release,
)
from nika.runtime.factory import resolve_backend, runtime_for_session
from nika.topology import load_topology
from nika.topology.catalog import SNDLIB_TOPOLOGY_NAMES
from nika.utils.session_id import resolve_session_tag
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.ci_depth import artifact_verify_only
from tests.support.integration_base import CliIntegrationTestCase, IntegrationTestCase
from tests.support.net_env import assert_verify_success
from tests.support.prerequisites import commands_available
from tests.support.scenario_evaluate import evaluate_scenario

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nightly,
    pytest.mark.usefixtures("docker_daemon"),
]


def _env_subset(name: str, available: set[str]) -> set[str] | None:
    """Optional CI subset from a comma-separated env var (None = no filter)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    selected = {item.strip() for item in raw.split(",") if item.strip()}
    unknown = sorted(selected - available)
    if unknown:
        raise ValueError(f"Unknown {name} entries: {unknown}")
    return selected


def _release_isp_variants() -> dict[str, set[tuple[str, str, str]]]:
    """``backend -> {(topo, igp, bgp_mode)}`` used by runnable benchmark releases.

    Only plain ``isp_<topo>`` scenarios; derived scenarios (RPKI, RTBH) have
    their own tests.
    """
    topos = set(SNDLIB_TOPOLOGY_NAMES)
    variants: dict[str, set[tuple[str, str, str]]] = {}
    for version in list_releases():
        for split in ("dev", "test"):
            # Raw rows: a release served only by its pinned engine may name
            # scenarios this NIKA does not have.
            release = load_release(version, split=split, read_tasks=False)
            rows = yaml.safe_load(release.cases_path.read_text(encoding="utf-8"))
            for case in rows["cases"]:
                topo = case["scenario"].removeprefix("isp_")
                if topo not in topos:
                    continue
                variants.setdefault(case.get("backend") or "kathara", set()).add(
                    (topo, case.get("igp") or "isis", case.get("bgp_mode") or "none")
                )
    return variants


_RELEASE_VARIANTS = _release_isp_variants()
_CI_TOPO_SET = _env_subset("NIKA_CI_ISP_TOPOS", set(SNDLIB_TOPOLOGY_NAMES))
_CI_BGP_MODES = _env_subset("NIKA_CI_ISP_BGP_MODES", {"ibgp_rr", "ebgp"})
KATHARA_VARIANTS = sorted(
    variant
    for variant in _RELEASE_VARIANTS.get("kathara", set())
    if (_CI_TOPO_SET is None or variant[0] in _CI_TOPO_SET)
    and (_CI_BGP_MODES is None or variant[2] in ("none", *_CI_BGP_MODES))
)
IGP_VARIANTS = [(t, i) for t, i, b in KATHARA_VARIANTS if b == "none"]
BGP_VARIANTS = [(t, i, b) for t, i, b in KATHARA_VARIANTS if b != "none"]
_KATHARA_TOPOS = {t for t, _, _ in KATHARA_VARIANTS}
_CLAB_TOPOS = {t for t, _, _ in _RELEASE_VARIANTS.get("containerlab", set())}


def _ci_filter(topos: tuple[str, ...]) -> tuple[str, ...]:
    if _CI_TOPO_SET is None:
        return topos
    return tuple(name for name in topos if name in _CI_TOPO_SET)


# Nokia SRL on shared GHA runners is unreliable beyond tiny SNDlib graphs.
CLAB_REPR_TOPOS = tuple(t for t in _ci_filter(("pdh",)) if t in _CLAB_TOPOS)
CLI_TRAFFIC_TOPOS = CLAB_REPR_TOPOS
SAMPLED_ISP_INJECT = tuple(
    item
    for item in (
        ("abilene", "isis", "none", "link_down"),
        ("janos-us", "isis", "ibgp_rr", "bgp_asn_misconfig"),
    )
    if item[:3] in KATHARA_VARIANTS
)


@pytest.mark.integration
class IspDockerTest(IntegrationTestCase):
    def _assert_contract_artifacts(
        self,
        row: dict,
        *,
        env,
        expected_properties: set[str],
    ) -> dict:
        """Full verify emits contract results; light start does not persist them.

        Under ``NIKA_CI_VERIFY_DEPTH=artifact``, light ``startup_verify_lab``
        already ran during env start — only assert session contract metadata.
        """
        session_dir = Path(row["session_dir"])
        assert row["validation_contract"] == VALIDATION_CONTRACT_FILENAME
        contract = ValidationContract.load(session_dir / VALIDATION_CONTRACT_FILENAME)
        assert expected_properties.issubset(
            {intent.property for intent in contract.intents}
        )
        if artifact_verify_only():
            return {"verified": True, "skipped": True, "reason": "artifact_verify_only"}
        result = env.verify_lab()
        if not result.get("verified"):
            # Shared CI runners occasionally miss a transient IGP adjacency
            # while reachability is already healthy; re-check once.
            time.sleep(5)
            result = env.verify_lab()
        assert_verify_success(result)
        validation = (result.get("details") or {}).get("validation")
        assert validation is not None, "verify_lab must emit contract validation"
        report = ValidationReport.model_validate(validation)
        report.write(session_dir / VALIDATION_RESULTS_FILENAME)
        assert report.contract_id == contract.contract_id
        assert report.status == "passed"
        assert {item.intent for item in report.results} == {
            intent.id for intent in contract.intents
        }
        assert all(item.evidence for item in report.results)
        return result

    @pytest.mark.parametrize(
        ("topo_name", "igp"), IGP_VARIANTS, ids=[f"{t}-{i}" for t, i in IGP_VARIANTS]
    )
    def test_topo_starts_verifies_and_destroys(self, topo_name: str, igp: str) -> None:
        ir = load_topology(topo_name)
        plan = compile_routing_plan(
            IgpConfig(topology=topo_name, igp=igp)  # type: ignore[arg-type]
        )
        scenario = f"isp_{topo_name}"
        session_id = self._start_env(
            scenario,
            ["--igp", igp],
        )
        lab_name = None
        try:
            row = self._assert_session_ready(session_id, scenario)
            lab_name = row["lab_name"]
            assert resolve_backend(row) == "kathara"
            params = row.get("scenario_params") or {}
            assert params.get("topo") == topo_name
            assert params.get("igp") == igp
            assert params.get("metric_strategy") == "constant"
            assert params.get("bgp_mode") == "none"

            env = get_net_env_instance(
                scenario,
                igp=igp,
                lab_name=lab_name,
            )
            result = self._assert_contract_artifacts(
                row,
                env=env,
                expected_properties={"reachability", "isolation"}
                | ({"adjacency"} if igp == "ospf" else set()),
            )

            runtime = runtime_for_session(row)
            nodes = set(runtime.list_nodes())
            routers = {n for n in nodes if not n.startswith("pc_")}
            stubs = {n for n in nodes if n.startswith("pc_")}
            assert len(routers) == len(ir.nodes) == plan.inventory["node_count"]
            assert len(stubs) == len(ir.nodes)
            for node in plan.nodes:
                assert node.device_name in routers
                assert f"pc_{node.device_name}" in stubs

            if artifact_verify_only():
                return
            assert result["details"]["inventory"]["link_count"] == len(ir.links)
            assert result["details"]["igp"] == igp
            assert result["details"]["bgp_mode"] == "none"
            assert result["details"]["traffic_stubs"] is True
            assert result["checks"].get("stub_gateway_reachable") is True
        finally:
            self._close_session(session_id)
            if lab_name:
                env = get_net_env_instance(
                    scenario,
                    igp=igp,
                    lab_name=lab_name,
                )
                assert not env.lab_exists()

    @pytest.mark.parametrize(
        ("topo_name", "igp", "bgp_mode"),
        BGP_VARIANTS,
        ids=[f"{t}-{i}-{b}" for t, i, b in BGP_VARIANTS],
    )
    def test_bgp_starts_verifies_and_destroys(
        self, topo_name: str, igp: str, bgp_mode: str
    ) -> None:
        isp_plan = compile_routing_plan(
            IgpConfig(topology=topo_name, igp=igp)  # type: ignore[arg-type]
        )
        bgp_plan = compile_bgp_plan(isp_plan, bgp_mode)  # type: ignore[arg-type]
        assert bgp_plan is not None
        scenario = f"isp_{topo_name}"
        session_id = self._start_env(
            scenario,
            ["--igp", igp, "--bgp-mode", bgp_mode],
        )
        lab_name = None
        try:
            row = self._assert_session_ready(session_id, scenario)
            lab_name = row["lab_name"]
            params = row.get("scenario_params") or {}
            assert params.get("bgp_mode") == bgp_mode
            env = get_net_env_instance(
                scenario,
                igp=igp,
                bgp_mode=bgp_mode,
                lab_name=lab_name,
            )
            result = self._assert_contract_artifacts(
                row,
                env=env,
                expected_properties={"reachability", "isolation", "adjacency"},
            )
            if artifact_verify_only():
                return
            assert result["checks"]["bgp_sessions"]
            assert result["checks"]["bgp_prefixes_propagated"]
            assert result["checks"]["bgp_infra_denied"]
            assert result["details"]["bgp_mode"] == bgp_mode
            assert result["details"]["traffic_stubs"] is True
        finally:
            self._close_session(session_id)
            if lab_name:
                env = get_net_env_instance(
                    scenario,
                    igp=igp,
                    bgp_mode=bgp_mode,
                    lab_name=lab_name,
                )
                assert not env.lab_exists()

    def test_abilene_ospf_ebgp_respects_as_boundaries(self) -> None:
        if _CI_TOPO_SET is not None and "abilene" not in _CI_TOPO_SET:
            pytest.skip("abilene excluded from NIKA_CI_ISP_TOPOS")
        if artifact_verify_only():
            pytest.skip("deep BGP boundary verify skipped under artifact depth")
        session_id = self._start_env(
            "isp_abilene",
            ["--igp", "ospf", "--bgp-mode", "ebgp"],
        )
        lab_name = None
        try:
            row = self._assert_session_ready(session_id, "isp_abilene")
            lab_name = row["lab_name"]
            env = get_net_env_instance(
                "isp_abilene",
                igp="ospf",
                bgp_mode="ebgp",
                lab_name=lab_name,
            )
            result = env.verify_lab()
            assert_verify_success(result)
            assert result["checks"]["igp_adjacencies"]
            assert result["checks"]["loopbacks_reachable"]
            assert result["checks"]["bgp_sessions"]
            assert result["checks"]["bgp_prefixes_propagated"]
            assert env.plan.inventory["igp_scope"] == "per_as"
            assert env.plan.inventory["igp_passive_boundary_links"]
        finally:
            self._close_session(session_id)
            if lab_name:
                env = get_net_env_instance(
                    "isp_abilene",
                    igp="ospf",
                    bgp_mode="ebgp",
                    lab_name=lab_name,
                )
                assert not env.lab_exists()

    def test_verify_failure_cleans_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original_init = Isp.__init__

        def short_verify_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            self.VERIFY_MAX_WAIT_SEC = 0
            self.VERIFY_RETRY_DELAY_SEC = 0

        def failing_verify(self):
            return build_lab_verify_result(
                scenario_name=self.LAB_NAME,
                verified=False,
                checks={"forced_failure": False},
            )

        monkeypatch.setattr(Isp, "__init__", short_verify_init)
        # Startup uses startup_verify_lab unless validation depth is full.
        monkeypatch.setattr(Isp, "verify_lab", failing_verify)
        monkeypatch.setattr(Isp, "startup_verify_lab", failing_verify)

        lab_name_box: dict[str, str] = {}
        original_get = get_net_env_instance

        def tracking_get(scenario_name: str, **kwargs):
            env = original_get(scenario_name, **kwargs)
            lab_name_box["lab_name"] = env.name
            return env

        monkeypatch.setattr(
            "nika.execution.env_start.get_net_env_instance", tracking_get
        )

        with pytest.raises(RuntimeError, match="Lab verification failed"):
            start_net_env(
                "isp_pdh",
                None,
                igp="isis",
                session_tag=resolve_session_tag(context="test"),
            )

        assert "lab_name" in lab_name_box
        env = original_get(
            "isp_pdh",
            igp="isis",
            lab_name=lab_name_box["lab_name"],
        )
        assert not env.lab_exists()


@pytest.mark.integration
class IspTrafficCompatDockerTest(IntegrationTestCase):
    """Several topos × static demands and fixture-backed dynamic replay.

    Assertions require real iperf3 processes on stub hosts during replay, not
    just a non-empty return payload. Skipped under artifact CI depth.
    """

    TRAFFIC_TOPOS = tuple(t for t in _ci_filter(("abilene",)) if t in _KATHARA_TOPOS)

    @pytest.fixture(autouse=True)
    def _skip_artifact_depth(self) -> None:
        if artifact_verify_only():
            pytest.skip("traffic replay skipped under artifact depth")

    def _tiny_series(
        self, series, *, n_flows: int = 3, duration_sec: int = 8, max_intervals: int = 1
    ):
        from nika.traffic.matrix.models import TrafficInterval, TrafficMatrixSeries

        intervals = []
        for i, src in enumerate(series.intervals[:max_intervals]):
            take = n_flows if i == 0 else max(1, n_flows // 2)
            flows = src.flows[:take] or series.intervals[0].flows[:1]
            assert flows, f"expected flows for interval {i}"
            intervals.append(
                TrafficInterval(index=i, duration_sec=duration_sec, flows=flows)
            )
        return TrafficMatrixSeries(
            topology=series.topology,
            source=series.source,
            intervals=tuple(intervals),
            sample_period_sec=duration_sec,
            unit_note=series.unit_note,
            path=series.path,
        )

    def _hosts_in_od(self, od: dict[str, dict[str, int]]) -> set[str]:
        hosts = set(od)
        for dests in od.values():
            hosts.update(dests)
        return hosts

    def _iperf_hosts(self, runtime, hosts: set[str]) -> set[str]:
        alive: set[str] = set()
        for host in hosts:
            out = (
                runtime.exec(host, "pgrep -a iperf3 || true", timeout=15) or ""
            ).strip()
            if "iperf3" in out:
                alive.add(host)
        return alive

    def _replay_and_assert_live(
        self,
        *,
        row: dict,
        topo_name: str,
        mode: str,
        scale: float = 1.0,
        max_intervals: int = 1,
        cache_root=None,
        n_flows: int = 3,
    ) -> list:

        from nika.traffic.matrix import resolve_traffic_series
        from nika.traffic.od_flows import ODFLowGenerator

        env = get_net_env_instance(
            f"isp_{topo_name}",
            igp="isis",
            lab_name=row["lab_name"],
        )
        kwargs = {}
        if cache_root is not None:
            kwargs["cache_root"] = cache_root
        resolved = resolve_traffic_series(topo_name, mode, **kwargs)
        assert resolved is not None
        assert resolved.source == ("dynamic" if mode == "dynamic" else "demands")
        series = self._tiny_series(
            resolved,
            n_flows=n_flows,
            duration_sec=8,
            max_intervals=max_intervals,
        )

        runtime = runtime_for_session(row)
        od_list = series.to_od_dicts(scale=scale, inventory=env.inventory)
        results: list[dict] = []
        odg = ODFLowGenerator(runtime)

        for index, (interval, od) in enumerate(
            zip(series.intervals, od_list, strict=True)
        ):
            assert od, f"interval {index} produced empty OD"
            hosts = self._hosts_in_od(od)
            for host in hosts:
                runtime.exec(host, "pkill -9 iperf3 || true", timeout=10)
            time.sleep(0.3)
            assert not self._iperf_hosts(runtime, hosts), (
                "iperf3 still alive after pkill"
            )

            labels = odg.start_traffic_background(
                od,
                interval=interval.duration_sec,
                unit="K",
                udp=True,
            )
            assert labels, f"interval {index}: no background flow labels"
            time.sleep(1.5)
            alive = self._iperf_hosts(runtime, hosts)
            assert alive, (
                f"interval {index}: no iperf3 processes on {sorted(hosts)} "
                f"after starting {labels}"
            )
            client_seen = False
            for host in alive:
                out = runtime.exec(host, "pgrep -a iperf3 || true", timeout=10) or ""
                if "iperf3 -c " in out:
                    client_seen = True
                    break
            assert client_seen, f"interval {index}: no iperf3 client (-c) among {alive}"

            time.sleep(max(0.5, interval.duration_sec - 1.5))
            results.append(
                {
                    "index": index,
                    "background": True,
                    "labels": labels,
                    "duration_sec": interval.duration_sec,
                    "flow_pairs": sum(len(v) for v in od.values()),
                    "iperf_hosts": sorted(alive),
                }
            )
        return results

    def _write_dynamic_fixture(self, topo: str, cache_root) -> None:
        from nika.topology import load_topology
        from nika.traffic.matrix import (
            dynamic_cache_dir,
            series_from_demands,
            write_normalized_series,
        )
        from nika.traffic.matrix.models import TrafficInterval, TrafficMatrixSeries

        base = series_from_demands(load_topology(topo), duration_sec=5)
        flows = base.intervals[0].flows[:4]
        series = TrafficMatrixSeries(
            topology=topo,
            source="dynamic",
            intervals=(
                TrafficInterval(index=0, duration_sec=5, flows=flows),
                TrafficInterval(index=1, duration_sec=5, flows=flows[:2] or flows),
            ),
            sample_period_sec=5,
            unit_note="docker fixture",
        )
        write_normalized_series(series, dynamic_cache_dir(topo, cache_root=cache_root))

    @pytest.mark.parametrize("topo_name", TRAFFIC_TOPOS)
    def test_demands_replay(self, topo_name: str) -> None:
        scenario = f"isp_{topo_name}"
        session_id = self._start_env(
            scenario,
            ["--igp", "isis"],
        )
        try:
            row = self._assert_session_ready(session_id, scenario)
            runtime = runtime_for_session(row)
            assert any(n.startswith("pc_") for n in runtime.list_nodes())

            env = get_net_env_instance(
                scenario,
                igp="isis",
                lab_name=row["lab_name"],
            )
            result = env.verify_lab()
            assert_verify_success(result)
            assert result["details"]["traffic_stubs"] is True

            payload = self._replay_and_assert_live(
                row=row,
                topo_name=topo_name,
                mode="demands",
                scale=0.5,
                max_intervals=1,
            )
            assert payload[0]["index"] == 0
            assert payload[0]["flow_pairs"] >= 1
            assert payload[0]["iperf_hosts"]
        finally:
            self._close_session(session_id)

    @pytest.mark.parametrize("topo_name", TRAFFIC_TOPOS)
    def test_dynamic_fixture_replay(self, topo_name: str, tmp_path) -> None:
        cache_root = tmp_path / ".nika_cache"
        self._write_dynamic_fixture(topo_name, cache_root)

        scenario = f"isp_{topo_name}"
        session_id = self._start_env(
            scenario,
            ["--igp", "isis"],
        )
        try:
            row = self._assert_session_ready(session_id, scenario)
            payload = self._replay_and_assert_live(
                row=row,
                topo_name=topo_name,
                mode="dynamic",
                max_intervals=2,
                cache_root=cache_root,
            )
            assert len(payload) == 2
            assert payload[0]["index"] == 0
            assert payload[1]["index"] == 1
            assert all(p["flow_pairs"] >= 1 and p["iperf_hosts"] for p in payload)
        finally:
            self._close_session(session_id)


@pytest.mark.integration
@pytest.mark.skipif(
    not commands_available("clab", "gnmic"), reason="Containerlab/gnmic not available"
)
class IspClabReprSmokeTest(CliIntegrationTestCase):
    def _env_args(
        self, topo: str, *, igp: str = "isis", bgp_mode: str = "ibgp_rr"
    ) -> list[str]:
        return [
            "--backend",
            "containerlab",
            "--device-profile",
            "nokia_srlinux",
            "--igp",
            igp,
            "--bgp-mode",
            bgp_mode,
        ]

    def _get_env(self, row: dict, topo: str):
        params = row.get("scenario_params") or {}
        return get_net_env_instance(
            f"isp_{topo}",
            backend="containerlab",
            igp=params.get("igp", "isis"),
            bgp_mode=params.get("bgp_mode", "ibgp_rr"),
            device_profile="nokia_srlinux",
            lab_name=row["lab_name"],
            topology_file=row.get("topology_file"),
            runtime_workdir=row.get("runtime_workdir"),
        )

    def _assert_semantic_tools(self, runtime, env) -> None:
        nodes = runtime.list_nodes()
        stubs = sorted(n for n in nodes if n.startswith("pc_"))
        routers = sorted(n for n in nodes if not n.startswith("pc_"))
        assert stubs and routers
        stub = stubs[0]
        out = runtime.exec(stub, "hostname || true", timeout=15) or ""
        assert out.strip()
        hosts = env.inventory.get("hosts") or []
        host0 = next(h for h in hosts if h["host"] == stub)
        assert runtime.ping_ok(stub, host0["gateway"], count=1)

    def _assert_traffic_cli(self, session_id: str) -> None:
        self._invoke_ok(
            [
                "traffic",
                "run",
                "matrix-replay",
                "--mode",
                "demands",
                "--unit",
                "K",
                "--max-intervals",
                "1",
                "--background",
            ]
        )
        runtime = runtime_for_session(self._session_row(session_id))
        for host in runtime.list_nodes():
            if host.startswith("pc_"):
                runtime.exec(host, "pkill -9 iperf3 || true", timeout=10)

    def _assert_inject(self, session_id: str, env) -> None:
        import random

        bgp_inv = env.inventory.get("bgp") or None
        dev, iface = link_endpoint(env.inventory, rng=random.Random(42))
        targets = {
            "bgp_asn_misconfig": {
                "host_name": originator_target(bgp_inv, random.Random(42))
            },
            "link_down": {"host_name": dev, "intf_name": iface},
        }
        for failure, inject in targets.items():
            self._inject_failure(failure, inject, session_id=session_id)
            self._assert_failure_injected(failure, session_id=session_id)

    @pytest.mark.parametrize("topo", CLAB_REPR_TOPOS)
    def test_repr_topo_verify_tools_traffic_inject(self, topo: str) -> None:
        scenario = f"isp_{topo}"
        session_id = self._start_env(scenario, self._env_args(topo))
        try:
            row = self._assert_session_ready(session_id, scenario)
            assert resolve_backend(row) == "containerlab"
            env = self._get_env(row, topo)
            if artifact_verify_only():
                # Light startup already passed; inject ground-truth path only.
                self._assert_inject(session_id, env)
                return
            assert_verify_success(env.verify_lab())
            runtime = runtime_for_session(row)
            self._assert_semantic_tools(runtime, env)
            if topo in CLI_TRAFFIC_TOPOS:
                self._assert_traffic_cli(session_id)
            self._assert_inject(session_id, env)
        finally:
            self._close_session(session_id)

    @pytest.mark.parametrize(
        ("topo", "igp", "bgp_mode"),
        [
            variant
            for variant in (
                ("pdh", "isis", "ibgp_rr"),
                ("dfn-bwin", "ospf", "ebgp"),
                ("di-yuan", "isis", "none"),
            )
            if variant in _RELEASE_VARIANTS.get("containerlab", set())
            and (_CI_TOPO_SET is None or variant[0] in _CI_TOPO_SET)
        ],
    )
    def test_live_fib_blackhole_and_recovery(
        self, topo: str, igp: str, bgp_mode: str
    ) -> None:
        from nika.service.lab import lab_api_for_runtime
        from nika.utils.polling import wait_until

        scenario = f"isp_{topo}"
        session_id = self._start_env(
            scenario, self._env_args(topo, igp=igp, bgp_mode=bgp_mode)
        )
        try:
            row = self._assert_session_ready(session_id, scenario)
            env = self._get_env(row, topo)
            healthy, result = evaluate_scenario(
                env, max_attempts=8, retry_delay_sec=5.0
            )
            assert healthy, result
            runtime = runtime_for_session(row)
            api = lab_api_for_runtime(runtime)
            component = next(c for c in igp_components(env.plan) if len(c) > 1)
            nodes = {node.device_name: node for node in env.plan.nodes}
            source, target = nodes[component[0]], nodes[component[-1]]
            prefix = target.loopback + "/32"
            assert not api.srl_blackhole_static_present(source.device_name, prefix)
            try:
                api.srl_add_blackhole_static(source.device_name, prefix)
                broken: dict = {}

                def blackhole_observed() -> bool:
                    nonlocal broken
                    broken = env.verify_lab()
                    fib = broken["details"]["fib"]
                    return (
                        broken["verified"] is False
                        and broken["checks"]["fib_all_pairs_reachable"] is False
                        # Other routers may still be re-reading their FIB;
                        # only the router under test must have been read.
                        and source.device_name
                        not in (fib.get("collection_errors") or {})
                        and any(
                            failure["source"] == source.device_name
                            and failure["target"] == target.device_name
                            and failure["reason"] == "discard_route"
                            for failure in fib["failures"]
                        )
                    )

                # One SR Linux verify_lab takes 1 to 2 minutes on 4 vCPUs.
                assert wait_until(blackhole_observed, 600, interval_s=5), broken[
                    "details"
                ]["fib"]
            finally:
                api._srl_candidate(
                    source.device_name,
                    f"delete /network-instance default static-routes route {prefix}",
                )
            # Wait for forwarding to converge after removing the discard route.
            recovered, result = evaluate_scenario(
                env, max_attempts=8, retry_delay_sec=5.0
            )
            assert recovered, result
            assert_verify_success(result)
        finally:
            self._close_session(session_id)


@pytest.mark.integration
class IspSampledFailureInjectTest(IntegrationTestCase):
    @pytest.mark.parametrize(
        "topo,igp,bgp_mode,failure",
        SAMPLED_ISP_INJECT,
        ids=[f"{t}-{i}-{b}-{p}" for t, i, b, p in SAMPLED_ISP_INJECT],
    )
    def test_inject_verifies(
        self, topo: str, igp: str, bgp_mode: str, failure: str
    ) -> None:
        scenario = f"isp_{topo}"
        params = resolve_inject_params(
            failure,
            scenario,
            "",
            seed=42,
            deploy_options={"igp": igp, "bgp_mode": bgp_mode},
        )
        env_args = ["--igp", igp, "--bgp-mode", bgp_mode]
        session_id = self._start_env(scenario, env_args)
        try:
            self._assert_session_ready(session_id, scenario)
            self._inject_failure(failure, params, session_id=session_id)
            self._assert_failure_injected(failure, session_id=session_id)
        finally:
            self._close_session(session_id)
