import json
from unittest.mock import MagicMock, patch

import pytest

from nika.firecracker import case, image, trial
from nika.firecracker.fib import linux_fib_digest

pytestmark = pytest.mark.unit


def test_fib_digest_ignores_dump_order_and_expiry_but_detects_nexthop_changes():
    default = {"dst": "default", "nhid": 1, "expires": 20}
    connected = {"dst": "192.0.2.0/24", "dev": "eth1"}
    group = {"id": 1, "group": [{"id": 2}]}
    member = {"id": 2, "gateway": "fe80::1", "dev": "eth1"}
    hops = [group, member]
    with pytest.raises(ValueError, match="Nexthop 2"):
        linux_fib_digest([default], [group])
    digest = linux_fib_digest([default, connected], hops)
    assert digest == linux_fib_digest([connected, {**default, "expires": 18}], hops)
    assert digest != linux_fib_digest(
        [default, connected], [group, {**member, "gateway": "fe80::2"}]
    )
    assert digest == linux_fib_digest(
        [default, connected], [*hops, {"id": 3, "gateway": "fe80::3", "dev": "eth1"}]
    )


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("status", ["match", "mismatch", "unsupported"])
def test_restore_records_fib_result_and_rejects_mismatch(
    tmp_path, monkeypatch, injected, status
):
    monkeypatch.setenv("NIKA_FIRECRACKER_VERIFY_FIB", "1")
    baseline = {"status": "captured", "digests": {"r1": "saved"}}
    if status == "unsupported":
        baseline = {"status": "unsupported", "reason": "No supported Linux routers"}
    after = (
        {"status": "captured", "digests": {"r1": "changed"}}
        if status == "mismatch"
        else baseline
    )
    lab = trial.TrialLab({}, trial_key="owned", owner="test")
    lab.dir = tmp_path
    # Injected snapshots must use their own baseline, not the healthy lab's.
    lab.image = image.LabImage(
        "image", tmp_path, "image", fib=None if injected else baseline
    )
    if injected:
        lab.case = case.CaseImage("case", tmp_path, lab.image, "case", True, baseline)
    with (
        patch("nika.remote.workflows.remote_rebind_session", return_value="trial"),
        patch("nika.remote.client.RemoteClient") as client,
        patch.object(trial, "capture_guest_fib", return_value=after) as capture,
        patch("nika.execution.session_close.close_session") as close,
        patch("nika.utils.session_store.SessionStore") as store,
        patch("nika.utils.logger.log_event") as log,
    ):
        store.return_value.get_session.side_effect = FileNotFoundError
        client.return_value.verify_session.return_value = {"ready": True}
        client.return_value.symptom.return_value = {"ok": True}
        if status == "mismatch":
            with pytest.raises(trial.VmmError, match="FIB mismatch.*r1"):
                lab.attach(session_id="trial")
            close.assert_called_once_with(
                session_id="trial", undeploy=False, status="error"
            )
        else:
            assert lab.attach(session_id="trial") == "trial"
            close.assert_not_called()
        capture.assert_called_once_with(tmp_path / trial.VSOCK, "trial")
        result = store.return_value.update_session.call_args.args[1]["firecracker"][
            "fib_verification"
        ]
        assert result["status"] == status
        assert log.call_args.kwargs["fib_verification"] == result


@pytest.mark.parametrize("linux_router", [False, True])
def test_fib_capture_only_reads_supported_routers(linux_router):
    from types import SimpleNamespace

    from nika.firecracker.fib import handle_session_fib
    from nika.net_env.routing.fib import LINUX_FIB_COMMAND
    from nika.runtime.spec import NodeIdentity, NodeRole

    nodes = {
        "client": NodeIdentity(NodeRole.HOST, ("linux",)),
        "srl": NodeIdentity(NodeRole.ROUTER, ("linux", "srlinux")),
    }
    if linux_router:
        nodes["r1"] = NodeIdentity(NodeRole.ROUTER, ("linux", "frr"))
    runtime = MagicMock()
    routes = [{"dst": "default", "nhid": 2}]
    nexthops = [{"id": 2, "gateway": "192.0.2.1", "dev": "eth1"}]
    runtime.exec.side_effect = [json.dumps(routes), json.dumps(nexthops)]
    env = SimpleNamespace(machine_identities=nodes, get_runtime=lambda: runtime)
    with (
        patch("nika.utils.session_store.SessionStore") as store,
        patch("nika.execution.session_close.session_net_env", return_value=env),
    ):
        store.return_value.get_session.return_value = {"status": "running"}
        result = handle_session_fib("owned")
    if linux_router:
        assert result["status"] == "captured"
        assert result["digests"] == {"r1": linux_fib_digest(routes, nexthops)}
        assert [call.args for call in runtime.exec.call_args_list] == [
            ("r1", LINUX_FIB_COMMAND),
            ("r1", "ip -j nexthop show"),
        ]
    else:
        assert result["status"] == "unsupported"
        runtime.exec.assert_not_called()
