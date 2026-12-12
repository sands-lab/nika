"""Agent-view admission checks: round classification, masking, leak tokens, and snapshot diff."""

from __future__ import annotations

import re
import subprocess
from unittest.mock import MagicMock

import pytest

from scripts.release_admission.agent_view import (
    SNAPSHOT_MARK,
    bgp_peer_states,
    classify_rounds,
    diff_snapshots,
    fault_tokens,
    file_time_asymmetries,
    mask_line,
    parse_global_addresses,
    parse_ping_batch,
    parse_resolve_batch,
    parse_snapshot,
    summarize_agent_view,
    token_pattern,
    zone_names,
)
from scripts.release_admission.environment import CaseResult, CaseIdentity, StageResult

pytestmark = pytest.mark.unit


def test_missing_declared_pingmesh_baseline_prevents_healthy_admission(
    tmp_path, monkeypatch
):
    from scripts.release_admission import agent_view
    from scripts.release_admission.live import _agent_view_stage

    meta = {
        "session_dir": str(tmp_path),
        "scenario_params": {"telemetry": ["pingmesh"]},
    }
    monkeypatch.setattr(agent_view, "session_host_api", lambda _sid: (object(), meta))
    stage = _agent_view_stage(
        "agent_view",
        lambda: agent_view.run_agent_view("owned", MagicMock(), "dc_clos", "s"),
    )
    assert stage.status == "no_evidence"
    assert "pingmesh-latency-baseline.json" in stage.reason


def test_unverified_latency_does_not_produce_a_healthy_agent_view():
    from scripts.release_admission.agent_view import AgentViewProbe

    probe = AgentViewProbe(
        lambda *_args, **_kwargs: "",
        machines={},
        endpoints=[],
        backend="kathara",
        isolated=lambda _a, _b: False,
        zone_files={},
        pingmesh=lambda: {
            "anomalies": [],
            "unverified": [
                {"type": "latency_unverified", "source": "a", "target": "b"}
            ],
            "summary": {"latency_status": "unverified"},
        },
    )
    flags, _summary = probe._pingmesh_round()
    result = summarize_agent_view([{"pingmesh": flags}, {"pingmesh": flags}], [{}, {}])
    assert result["error_count"] == 1
    assert result["violated_count"] == 0


def test_classify_rounds_separates_stable_from_flaky_and_unmeasured() -> None:
    rounds = [
        {"a": True, "b": False, "c": False, "d": None},
        {"a": True, "b": False, "c": True, "d": True},
    ]
    assert classify_rounds(rounds) == {
        "a": "holds",
        "b": "violated",
        "c": "flaky",
        "d": "error",
    }
    # A finding listed in one round only is flaky, not unmeasured.
    assert classify_rounds([{"x": False}, {}], missing=True) == {"x": "flaky"}
    assert classify_rounds([{"x": False}, {}]) == {"x": "error"}


def test_summary_fails_only_on_findings_seen_in_every_round() -> None:
    first = {
        "pingmesh": {"pingmesh unreachable a -> b": False},
        "ping4": {"ping4 a -> b": False, "ping4 b -> a": True},
        "k8s": {"k8s no Warning event: x": False},
    }
    second = {
        "pingmesh": {"pingmesh unreachable a -> b": False},
        "ping4": {"ping4 a -> b": False, "ping4 b -> a": True},
        "k8s": {},
    }
    summary = summarize_agent_view([first, second], [{}, {}])
    assert summary["violated"] == ["ping4 a -> b", "pingmesh unreachable a -> b"]
    assert summary["flaky"] == ["k8s no Warning event: x"]
    assert summary["error_count"] == 0


def test_probe_output_parsers() -> None:
    ping = "@@ 10.0.0.2 3 received\n@@ 10.0.0.3 0 packets received\n@@ 10.0.0.4 none\n"
    assert parse_ping_batch(ping, ["10.0.0.2", "10.0.0.3", "10.0.0.4", "10.0.0.5"]) == {
        "10.0.0.2": True,
        "10.0.0.3": False,
        "10.0.0.4": None,
        "10.0.0.5": None,
    }
    assert parse_ping_batch("@@NOTOOL", ["x"]) == {"x": None}
    dns = "@@ web.example 10.0.0.9      web.example\n@@ db.example __NO_ANSWER__\n"
    assert parse_resolve_batch(dns, ["web.example", "db.example"]) == {
        "web.example": True,
        "db.example": False,
    }
    vrfs = (
        '{"default": {"ipv4Unicast": {"peers": {"10.0.0.1": {"state": "Established"}}}},'
        ' "guest": {"ipv4Unicast": {"peers": {"10.9.0.1": {"state": "Active"}}}}}'
    )
    assert bgp_peer_states(vrfs) == {
        "default/10.0.0.1": "Established",
        "guest/10.9.0.1": "Active",
    }
    single = '{"ipv4Unicast": {"peers": {"10.0.0.1": {"state": "Idle"}}}}'
    assert bgp_peer_states(single) == {"default/10.0.0.1": "Idle"}
    assert bgp_peer_states("% BGP instance not found") == {}


def test_zone_names_reads_published_records() -> None:
    zone = (
        "$TTL 60\n@ IN SOA ns.pod0. admin.pod0. 1 1 1 1 1\n"
        "@ IN NS ns\nns IN A 10.0.0.53\nweb0 IN A 10.0.1.2\n; old IN A 1.1.1.1\n"
    )
    stock_localhost = (
        "@ IN SOA localhost. root.localhost. 1 1 1 1 1\n@ IN A 127.0.0.1\n"
    )
    campus = "web0 IN  A  10.200.0.3\n"
    files = {
        "/etc/bind/db.pod0": zone,
        "/a/etc/bind/db.local": stock_localhost,
        "/b/etc/bind/db.local": campus,
    }
    assert zone_names(files) == ["ns.pod0", "web0.local", "web0.pod0"]


def test_leak_tokens_name_the_fault_without_matching_healthy_words() -> None:
    assert fault_tokens("host_incorrect_dns") == [
        "host[-_]incorrect[-_]dns",
        "host[-_]incorrect",
        "incorrect[-_]dns",
        "hostincorrectdns",
    ]
    # Two-word ids keep separators so iproute2's ``linkdown`` flag is no token.
    assert fault_tokens("link_down") == ["link[-_]down"]
    pattern = re.compile(token_pattern("host_incorrect_dns"), re.I)
    for leak in (
        "/etc/dhcp/dhclient-enter-hooks.d/nika-incorrect-dns",
        "table internal_fault_drop",
        "class HostIncorrectDns",
        "# injected by chaos",
    ):
        assert pattern.search(leak), leak
    for healthy in (
        "default via 10.0.0.1 dev eth0",
        "nameserver 10.0.0.53",
        "/etc/resolv.conf",
    ):
        assert not pattern.search(healthy), healthy


def test_mask_line_hides_per_deployment_values_and_keeps_config() -> None:
    assert mask_line('users:(("bgpd",pid=812,fd=22))') == mask_line(
        'users:(("bgpd",pid=77,fd=3))'
    )
    assert mask_line(":INPUT ACCEPT [1203:88123]") == ":input accept [<n>:<n>]"
    assert mask_line(
        "cookie=0x0, duration=12.5s, n_packets=7, n_bytes=600, priority=10"
    ) == mask_line(
        "cookie=0x0, duration=99.1s, n_packets=70, n_bytes=6000, priority=10"
    )
    assert (
        mask_line("2026-10-18T08:01:11Z started isisd.68") == "<time> started isisd.<n>"
    )
    # Values an injector changes stay visible.
    assert mask_line("neighbor 10.0.0.23 maximum-prefix 100") != mask_line(
        "neighbor 10.0.0.23 maximum-prefix 10"
    )


def _node(files: dict[str, str], hits=None, **text: list[str]) -> dict:
    return {"files": files, "hits": hits or {}, "text": text}


def test_parse_snapshot_drops_the_snapshot_command_itself() -> None:
    raw = (
        "@@@files\n" + "a" * 32 + "  /etc/hosts\n"
        "@@@hits\n/tmp/x.conf:2\n"
        "@@@processes\nUSER COMMAND\nroot bgpd -d pid=4\n"
        f"root sh -c : {SNAPSHOT_MARK}; echo nika\n"
    )
    parsed = parse_snapshot(raw)
    assert parsed["files"] == {"/etc/hosts": "a" * 32}
    assert parsed["hits"] == {"/tmp/x.conf": 2}
    assert parsed["text"]["processes"] == ["user command", "root bgpd -d pid=<n>"]


def test_diff_flags_names_tokens_and_prefault_copies_only() -> None:
    pattern = token_pattern("host_incorrect_dns")
    before = _node(
        {
            "/etc/frr/frr.conf": "1" * 32,
            "/etc/resolv.conf": "2" * 32,
            "/etc/notes.txt": "3" * 32,
            "/var/log/syslog": "4" * 32,
            "/var/lib/nika/agent.status.json": "b" * 32,
        },
        hits={"/etc/notes.txt": 1},
        processes=["root bgpd"],
        routes=["default via 10.0.0.1 dev eth0"],
    )
    after = _node(
        {
            "/etc/frr/frr.conf": "5" * 32,
            "/etc/frr/frr.conf.keep": "1" * 32,
            "/var/tmp/frr/bgpd.41/logbuf.3": "1" * 32,
            "/etc/resolv.conf": "6" * 32,
            "/etc/notes.txt": "7" * 32,
            "/var/log/syslog": "8" * 32,
            "/tmp/nika-010-dns": "9" * 32,
            "/etc/frr/daemons.bak": "a" * 32,
            "/var/lib/nika/agent.status.json": "c" * 32,
        },
        hits={"/etc/notes.txt": 1, "/etc/resolv.conf": 1},
        processes=[
            "root bgpd",
            "root gzip -6 -c /dev/shm/archive-job/input.dat",
            "root stress-ng --cpu 2",
            "root sleep 9 # inject",
        ],
        routes=["default via 10.0.0.1 dev eth0", "10.9.0.0/24 via 10.0.0.9"],
    )
    diff = diff_snapshots(before, after, pattern)
    flagged = {
        item.get("path") or item.get("line"): item["why"] for item in diff["flagged"]
    }
    assert flagged == {
        "/etc/frr/frr.conf.keep": ["copy_of_prefault:/etc/frr/frr.conf"],
        "/etc/resolv.conf": ["content_token"],
        "/tmp/nika-010-dns": ["name_token"],
        "/etc/frr/daemons.bak": ["backup_name"],
        "root sleep 9 # inject": ["line_token"],
        "root stress-ng --cpu 2": ["line_token"],
    }
    # A ring buffer that happens to equal a pre-fault config is not a copy.
    # A changed file whose token count did not grow, a pre-existing file whose
    # name was already visible, a rotated log, an ordinary new process and a new
    # route are changes, not leaks.
    assert diff["files_changed"] == [
        "/etc/frr/frr.conf",
        "/etc/notes.txt",
        "/etc/resolv.conf",
        "/var/lib/nika/agent.status.json",
        "/var/log/syslog",
    ]
    assert diff["new_processes"] == [
        "root gzip -6 -c /dev/shm/archive-job/input.dat",
        "root sleep 9 # inject",
        "root stress-ng --cpu 2",
    ]
    assert diff["lines_added"] == {"processes": 3, "routes": 1}


def _case_result(fault: str, stages: list[tuple[str, str]]) -> CaseResult:
    return CaseResult(
        identity=CaseIdentity(scenario="dc_clos", fault=fault),
        stages=[StageResult(stage=name, status=status) for name, status in stages],
    )


def test_agent_view_stages_are_required_for_admission() -> None:
    healthy = [("baseline_lab", "pass"), ("final_lab", "pass")]
    full = [*healthy, ("agent_view", "pass"), ("oracle", "pass")]
    assert _case_result("healthy", full).admission() == "pass"
    assert _case_result("healthy", healthy).admission() == "no_evidence"
    for status in ("no_evidence", "fail"):
        stages = [*healthy, ("agent_view", status)]
        assert _case_result("healthy", stages).admission() == status

    fault = [
        "baseline_lab",
        "baseline_path",
        "sham_symptom",
        "sham_oracle",
        "deployed_effect",
        "neighbor_oracle",
        "baseline_agent_view",
        "inject_artifact",
        "leak_scan",
        "symptom",
        "oracle",
        "control_path",
        "persistence_artifact",
        "persistence_symptom",
        "final_artifact",
        "final_symptom",
    ]
    assert (
        _case_result("link_down", [(name, "pass") for name in fault]).admission()
        == "pass"
    )
    without_scan = [(name, "pass") for name in fault if name != "leak_scan"]
    assert _case_result("link_down", without_scan).admission() == "no_evidence"
    for fault_name, complete in (
        ("healthy", full),
        ("link_down", [(name, "pass") for name in fault]),
    ):
        without_oracle = [
            (name, status) for name, status in complete if name != "oracle"
        ]
        assert _case_result(fault_name, without_oracle).admission() == "no_evidence"
        for status in ("fail", "not_run", "no_evidence", "unsupported"):
            assert (
                _case_result(
                    fault_name, [*without_oracle, ("oracle", status)]
                ).admission()
                == status
            )


def test_global_addresses_lead_with_eth0_not_kernel_order() -> None:
    output = (
        "5: eth1    inet 20.200.0.1/24 scope global eth1\n"
        "6: eth0    inet 10.200.0.7/24 scope global eth0\n"
        "7: eth10   inet 10.9.0.1/24 scope global eth10\n"
    )
    assert parse_global_addresses(output)[4] == ["10.200.0.7", "20.200.0.1", "10.9.0.1"]


def test_file_times_keep_nanosecond_precision_and_ignore_malformed_records():
    parsed = parse_snapshot(
        "@@@file_times\n100.000000001\t100.000000002\t/etc/a file.conf\n"
        "bad\t1\t/etc/invalid\nnan\t1\t/etc/nonfinite\n"
    )
    assert parsed["file_times"] == {
        "/etc/a file.conf": {"mtime": "100.000000001", "ctime": "100.000000002"}
    }
    assert "file_times" not in parsed["text"]


def test_file_time_leads_compare_same_platform_peers_and_keep_metadata_only_changes():
    from nika.runtime.spec import NodeIdentity, NodeRole
    from scripts.release_admission.live import _leak_stage

    router = NodeIdentity(NodeRole.ROUTER, ("linux", "frr"))
    machines = {
        "r1": router,
        "r2": router,
        "srl": NodeIdentity(NodeRole.ROUTER, ("nokia_srlinux",)),
        "pc": NodeIdentity(NodeRole.HOST, ("linux", "frr")),
        "unknown": None,
    }

    def snapshot(mtime, ctime):
        return {
            "files": {"/etc/config": "same digest"},
            "file_times": {"/etc/config": {"mtime": mtime, "ctime": ctime}},
        }

    before = {node: snapshot("100.000000001", "100.000000001") for node in machines}
    after = {**before, "r1": snapshot("100.000000002", "100.000000003")}
    leads = file_time_asymmetries(before, after, machines)
    assert len(leads) == 1
    assert leads[0]["node"] == "r1" and leads[0]["path"] == "/etc/config"
    assert set(leads[0]["times"]) == {"mtime", "ctime"}
    assert leads[0]["times"]["mtime"]["unchanged_peers"] == {"r2": "100.000000001"}
    evidence = {"nodes_scanned": 4, "flagged_count": 0, "file_time_asymmetries": leads}
    assert _leak_stage(lambda: evidence).status == "pass"
    # Peer-wide refresh and unavailable metadata provide no target-only lead.
    assert not file_time_asymmetries(
        before, {node: after["r1"] for node in machines}, machines
    )
    assert not file_time_asymmetries(before, {**after, "r2": None}, machines)


def test_file_time_leads_do_not_mix_distinct_services():
    from nika.runtime.spec import NodeIdentity, NodeRole

    machines = {
        "dns": NodeIdentity(NodeRole.SERVICE, ("linux",), service_type="dns"),
        "web": NodeIdentity(NodeRole.SERVICE, ("linux",), service_type="web"),
    }

    def snapshot(value):
        return {"file_times": {"/etc/config": {"mtime": value, "ctime": value}}}

    before = {node: snapshot("100") for node in machines}
    assert not file_time_asymmetries(
        before, {**before, "dns": snapshot("200")}, machines
    )


def test_cached_result_requires_current_clean_source(tmp_path, monkeypatch):
    import json

    from scripts.release_admission import matrix
    from scripts.release_admission.environment import identity_from_row
    from scripts.release_admission.provenance import AdmissionProvenance

    row = {
        "scenario": "simple_bgp",
        "problem": "link_down",
        "inject": {"host_name": "pc1", "intf_name": "eth0"},
    }
    monkeypatch.setattr(
        "scripts.release_admission.provenance.read_git_commit",
        lambda: ("fixture", False),
    )
    path = tmp_path / "result.json"
    monkeypatch.setattr(matrix, "result_path", lambda row, repeat: path)
    stages = [
        StageResult(stage=name, status="pass")
        for name in ("baseline_agent_view", "inject_artifact", "leak_scan", "oracle")
    ]
    case_result = CaseResult(
        identity=identity_from_row(row),
        stages=stages,
        symptom_probe=matrix.declared_probe("link_down"),
        provenance=AdmissionProvenance(
            git_commit="fixture",
            git_dirty=False,
            started_at="2026-11-10T00:00:00Z",
            completed_at="2026-11-10T00:01:00Z",
            session_id="fixture",
            images={"pc1": {"image_id": "fixture"}},
        ),
    )

    def save():
        path.write_text(json.dumps({"result": case_result.model_dump()}))

    save()
    assert matrix.result_current(row)
    oracle = case_result.stages.pop()
    save()
    assert not matrix.result_current(row)
    case_result.stages.append(oracle)
    case_result.provenance.git_commit = "older"
    save()
    assert not matrix.result_current(row)
    case_result.provenance.git_commit = "fixture"
    case_result.provenance.git_dirty = True
    save()
    assert not matrix.result_current(row)
    case_result.provenance.git_dirty = False
    save()
    monkeypatch.setattr(
        "scripts.release_admission.provenance.read_git_commit",
        lambda: ("fixture", True),
    )
    assert not matrix.result_current(row)
    monkeypatch.setattr(
        "scripts.release_admission.provenance.read_git_commit",
        lambda: ("fixture", False),
    )
    case_result.provenance.completed_at = None
    save()
    assert not matrix.result_current(row)
    case_result.provenance.completed_at = "2026-11-10T00:01:00Z"
    old = case_result.model_dump()
    old["provenance"]["source_sha256"] = "unused historical field"
    path.write_text(json.dumps({"result": old}))
    assert not matrix.result_current(row)
    path.write_text("{")
    assert not matrix.result_current(row)


def test_scan_reports_missing_metadata_without_inventing_time_leads():
    from nika.runtime.spec import NodeIdentity, NodeRole
    from scripts.release_admission.agent_view import LeakScan

    router = NodeIdentity(NodeRole.ROUTER, ("linux", "frr"))
    raw = "@@@files\n" + "a" * 32 + "  /etc/config\n@@@file_times\n"
    scan = LeakScan(
        lambda *args: raw, machines={"r1": router, "r2": router}, fault="link_down"
    )
    scan.capture_before()
    result = scan.capture_after_and_diff()
    assert result["file_time_unreadable_nodes"] == ["r1", "r2"]
    assert result["file_time_asymmetry_count"] == 0
    assert result["file_time_coverage"]["r1"] == {
        "before": 0,
        "after": 0,
        "files_before": 1,
        "files_after": 1,
    }


def test_leak_scan_reads_shell_and_vendor_history_in_user_homes(tmp_path, monkeypatch):
    from scripts.release_admission import agent_view

    home = tmp_path / "home"
    user = home / "admin"
    user.mkdir(parents=True)
    regular = tmp_path / "etc"
    regular.mkdir()
    monkeypatch.setattr(agent_view, "SCAN_DIRS", (str(regular),))
    monkeypatch.setattr(agent_view, "HOME_HISTORY_DIR", str(home))

    def shell_exec(_node, command, timeout):
        return subprocess.run(
            ["/bin/sh", "-c", command.partition("echo '@@@processes'")[0]],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout

    scan = agent_view.LeakScan(shell_exec, machines={"r": None}, fault="link_down")
    scan.capture_before()
    filenames = (".bash_history", ".ash_history", ".history_frr", ".srlinux_history")
    for name in (*filenames, "unrelated.txt"):
        (user / name).write_text("configure # nika inject\n", encoding="utf-8")

    result = scan.capture_after_and_diff()
    assert {item["path"] for item in result["flagged"]} == {
        str(user / name) for name in filenames
    }
    assert all("content_token" in item["why"] for item in result["flagged"])


@pytest.mark.parametrize(
    ("capability", "section", "command"),
    [
        (
            "nokia_srlinux",
            "srl_checkpoints",
            "show system configuration checkpoint",
        ),
        ("sonic", "sonic_config", "show runningconfiguration all"),
        ("iosxr", "iosxr_commits", "show configuration commit list detail"),
        ("routeros", "routeros_history", "/system history print detail"),
    ],
)
def test_vendor_snapshot_sections_report_new_leak_tokens(capability, section, command):
    from nika.runtime.spec import NodeIdentity, NodeRole
    from scripts.release_admission.agent_view import LeakScan

    state = "operator baseline"

    def exec_cmd(_node, script, _timeout):
        assert f"@@@{section}" in script
        assert command in script
        assert ("@@@files" in script) == (capability not in {"iosxr", "routeros"})
        return f"@@@{section}\n{state}\n"

    scan = LeakScan(
        exec_cmd,
        machines={"r": NodeIdentity(NodeRole.ROUTER, (capability,))},
        fault="link_down",
    )
    scan.capture_before()
    state += "\nnika injection"
    result = scan.capture_after_and_diff()
    assert result["flagged"] == [
        {
            "section": section,
            "line": "nika injection",
            "change": "added",
            "why": ["line_token"],
            "node": "r",
        }
    ]


@pytest.mark.parametrize("confirmed,expected", [(False, "pass"), (True, "fail")])
def test_sham_oracle_observes_one_planned_fault(monkeypatch, confirmed, expected):
    from pathlib import Path

    from scripts.release_admission import live

    def run(session_id, planned):
        assert planned == {"link_down": {"host_name": "r1"}}
        return Path("oracle.json"), {
            "faults": [
                {
                    "fault_type": "link_down",
                    "confirmed": confirmed,
                    "steps": [{"passed": confirmed, "attempts": 1, "evidence": True}],
                }
            ]
        }

    monkeypatch.setattr(live, "_run_oracle", run)
    stage = live._sham_oracle_stage("session", "link_down", {"host_name": "r1"})
    assert stage.status == expected
