"""Packet-filter recovery preserves rules owned by other faults."""

import json
from unittest.mock import Mock

import pytest

from nika.failures.forwarding_encapsulation_policy import acl
from nika.failures.support.nft_recovery import NftDropRecovery
from nika.platforms.fault_ops import RouterFaultOps

pytestmark = pytest.mark.unit


class NftRuntime:
    def __init__(self):
        self.handles = {1}
        self.fail_add = False

    def exec(self, node, command):
        if "delete rule" in command:
            self.handles.remove(int(command.split()[-1]))
            return ""
        return json.dumps(
            {
                "nftables": [
                    {
                        "rule": {
                            "family": "inet",
                            "table": "filter",
                            "chain": "input",
                            "handle": handle,
                        }
                    }
                    for handle in self.handles
                ]
            }
        )

    def add_nft_drop_rule(self, node, rule, *, family):
        self.handles.add(max(self.handles) + 1)
        if self.fail_add:
            raise RuntimeError("partial add")


@pytest.mark.parametrize("partial", [False, True])
def test_nft_recovery_preserves_existing_and_later_rules(partial):
    runtime = NftRuntime()
    recovery = NftDropRecovery()
    runtime.fail_add = partial
    if partial:
        with pytest.raises(RuntimeError, match="partial add"):
            recovery.add(runtime, "host", "drop")
    else:
        recovery.add(runtime, "host", "drop")
    runtime.handles.add(99)
    assert recovery.restore(runtime)
    assert recovery.restore(runtime)
    assert runtime.handles == {1, 99}


def test_nft_recovery_reports_incomplete_tracking_after_failed_read(monkeypatch):
    runtime = NftRuntime()
    recovery = NftDropRecovery()
    read = recovery._handles
    calls = 0

    def handles(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("ruleset read failed")
        return read(*args)

    monkeypatch.setattr(recovery, "_handles", handles)
    with pytest.raises(RuntimeError, match="ruleset read failed"):
        recovery.add(runtime, "host", "drop")
    assert runtime.handles == {1, 2}
    assert recovery.restore(runtime) is False
    assert runtime.handles == {1, 2}


@pytest.mark.parametrize(
    ("fault", "check", "block"),
    [
        (acl.BGPAclBlock, "bgp_transport_blocked", "block_bgp_transport"),
        (acl.OSPFAclBlock, "ospf_blocked", "block_ospf"),
    ],
)
def test_native_acl_recovery_requires_a_complete_snapshot(
    monkeypatch, fault, check, block
):
    ops = Mock(spec=RouterFaultOps)
    ops.save_config.return_value = "original"
    monkeypatch.setattr(acl, "native_fault_ops", lambda *_: ops)
    failure = fault(None)
    params = failure.parse_params({"host_name": "r1"})
    getattr(ops, check).side_effect = [OSError("read failed"), False, True, False]
    with pytest.raises(OSError, match="read failed"):
        failure.inject_fault(params)
    assert not failure.recover_fault(params)["verified"]
    getattr(ops, block).assert_not_called()
    ops.restore_config.assert_not_called()

    getattr(ops, block).side_effect = OSError("ack lost")
    with pytest.raises(OSError, match="ack lost"):
        failure.inject_fault(params)
    assert not failure.recover_fault(params)["verified"]
    ops.restore_config.assert_called_once_with("original")
    assert failure.recover_fault(params)["verified"]

    # Reusing the same failure must not restore the preceding attempt's snapshot.
    ops.restore_config.reset_mock()
    ops.save_config.side_effect = OSError("snapshot unavailable")
    with pytest.raises(OSError, match="snapshot unavailable"):
        failure.inject_fault(params)
    assert not failure.recover_fault(params)["verified"]
    ops.restore_config.assert_not_called()


@pytest.mark.parametrize(
    "fault,select,apply,read,entries",
    [
        (
            acl.BGPAclBlock,
            "srl_bgp_acl_drop_179_entries",
            "srl_add_bgp_acl_drop_179",
            "srl_bgp_acl_drop_179_present",
            {12: "destination-port"},
        ),
        (
            acl.OSPFAclBlock,
            "srl_ospf_acl_drop_entry",
            "srl_add_ospf_acl_drop",
            "srl_ospf_acl_drop_present",
            12,
        ),
    ],
)
def test_srl_recovery_uses_only_this_attempts_entries(
    monkeypatch, fault, select, apply, read, entries
):
    monkeypatch.setattr(acl, "native_fault_ops", lambda *_: None)
    failure = fault(None)
    runtime = failure.runtime = Mock(backend="containerlab")
    getattr(runtime, select).side_effect = [entries, OSError("read failed")]
    getattr(runtime, apply).side_effect = OSError("reset failed")
    getattr(runtime, read).return_value = False
    r1, r2 = (failure.parse_params({"host_name": name}) for name in ("r1", "r2"))

    with pytest.raises(OSError, match="reset failed"):
        failure.inject_fault(r1)
    getattr(runtime, apply).assert_called_once_with("r1", entries)
    assert not failure.recover_fault(r2)["verified"]
    assert failure.recover_fault(r1)["verified"]
    with pytest.raises(OSError, match="read failed"):
        failure.inject_fault(r2)
    assert not failure.recover_fault(r2)["verified"]
    runtime.srl_run_script.assert_called_once()
    host, commands = runtime.srl_run_script.call_args.args
    assert host == "r1" and "delete /acl acl-filter cpm type ipv4 entry 12" in commands


def test_nft_recovery_concurrent_and_reused_handle() -> None:
    import json
    from types import SimpleNamespace

    from nika.failures.support.nft_recovery import NftDropRecovery

    rules: dict[int, str] = {}

    def execute(node, command):
        if "delete rule" in command:
            del rules[int(command.split()[-1])]
            return ""
        if "list chain" in command:
            return "\n".join(f"{rule} # handle {h}" for h, rule in rules.items())
        return json.dumps(
            {
                "nftables": [
                    {
                        "rule": {
                            "chain": "input",
                            "table": "filter",
                            "family": "inet",
                            "handle": h,
                            "expr": [rule],
                        }
                    }
                    for h, rule in rules.items()
                ]
            }
        )

    runtime = SimpleNamespace(
        exec=execute,
        add_nft_drop_rule=lambda node, rule, **kw: rules.update(
            {101: rule, 202: "accept"}
        ),
    )
    recovery = NftDropRecovery()
    recovery.add(runtime, "node", "drop")
    assert recovery.restore(runtime)
    assert rules == {202: "accept"}
    recovery = NftDropRecovery()
    recovery.add(runtime, "node", "drop")
    rules[101] = "accept"
    assert not recovery.restore(runtime)
    assert rules == {101: "accept", 202: "accept"}
