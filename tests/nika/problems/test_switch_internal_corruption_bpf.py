"""Controller-only egress classifier loading and cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from nika.problems.forwarding_encapsulation_policy import (
    switch_internal_corruption_bpf as bpf,
)
from nika.problems.forwarding_encapsulation_policy.switch_internal_corruption_bpf import (
    SwitchNamespaceBitflip,
)
from nika.runtime.base import RuntimeCapabilityError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("backend", ["containerlab", "kathara"])
def test_loader_is_labelled_for_lab_teardown(backend: str) -> None:
    runtime = SimpleNamespace(lab_name="min3clos__lab")
    bitflip = SwitchNamespaceBitflip(runtime, backend)
    loader = MagicMock()
    loader.wait.return_value = {"StatusCode": 0}
    loader.logs.return_value = b""
    client = MagicMock()
    client.containers.create.return_value = loader
    wire = MagicMock()
    wire.egress_dev.return_value = "nwaaaaaaaaaaaa"
    wire.ingress_redirect.return_value = None
    wire.uses_docker = backend == "kathara"
    wire.egress_filters.return_value = "[]"

    with (
        patch.object(bpf, "docker_client", return_value=client),
        patch.object(bpf, "ensure_nika_docker_images"),
        patch.object(bpf, "_local_object", return_value=None),
        patch.object(bpf, "HostTcController", return_value=wire),
    ):
        bitflip.attach("spine", "eth1", 42)

    kwargs = client.containers.create.call_args.kwargs
    assert kwargs["labels"]["nika.lab_name"] == "min3clos__lab"
    assert kwargs["privileged"] is True
    assert kwargs["network_mode"] == "host"
    loader.remove.assert_called_with(force=True)


@pytest.mark.parametrize("shared", [True, False])
def test_failed_bridge_classifier_load_cleans_only_empty_qdiscs(shared: bool) -> None:
    bitflip = SwitchNamespaceBitflip(SimpleNamespace(), "kathara")
    wire = MagicMock()
    wire.egress_dev.return_value = "veth123"
    wire.ingress_redirect.return_value = None
    wire.ingress_filters.return_value = "filter protocol all" if shared else ""
    wire.egress_filters.return_value = ""

    with (
        patch.object(bpf, "HostTcController", return_value=wire),
        patch.object(bitflip, "_load", side_effect=RuntimeError("loader failed")),
        pytest.raises(RuntimeError, match="loader failed"),
    ):
        bitflip.attach("spine", "eth1", 42)

    wire.add_clsact.assert_called_once_with("veth123")
    if shared:
        wire.delete_clsact.assert_not_called()
    else:
        wire.delete_clsact.assert_called_once_with("veth123")


def test_local_object_cache_distinguishes_seed_and_program() -> None:
    def compile_object(args, **kwargs):
        if args[0] == "tc":
            return SimpleNamespace(stdout=b"tc utility, libbpf")
        seed = next(arg for arg in args if arg.startswith("-DSEED="))
        return SimpleNamespace(stdout=kwargs["input"] + seed.encode())

    with patch.object(bpf.subprocess, "run", side_effect=compile_object) as run:
        try:
            assert bpf._local_object(b"first", 1) == b"first-DSEED=1"
            assert bpf._local_object(b"first", 2) == b"first-DSEED=2"
            assert bpf._local_object(b"second", 1) == b"second-DSEED=1"
            run.reset_mock()
            assert bpf._local_object(b"first", 1) == b"first-DSEED=1"
            run.assert_not_called()
        finally:
            bpf._local_object.cache_clear()


def test_local_classifier_preserves_wire_redirect_and_removes_object() -> None:
    bitflip = SwitchNamespaceBitflip(SimpleNamespace())
    wire = MagicMock(uses_docker=False)
    wire.egress_dev.return_value = "veth123"
    wire.wire_partner.return_value = wire.ingress_redirect.return_value = "veth456"
    wire.ingress_filters.return_value = "redirect to device veth456"
    wire.egress_filters.side_effect = [
        "[]",
        '[{"kind":"bpf","pref":10},{"kind":"bpf","pref":10,'
        '"options":{"bpf_name":"tc_egress.o:[classifier]"}}]',
        "[]",
    ]

    def inspect_object(dev, priority, path):
        assert dev == "veth123" and priority == 10
        assert Path(path).name == "tc_egress.o"
        assert Path(path).read_bytes() == b"compiled"

    wire.load_egress_bpf.side_effect = inspect_object
    with (
        patch.object(bpf, "HostTcController", return_value=wire),
        patch.object(bpf, "_local_object", return_value=b"compiled"),
    ):
        bitflip.attach("spine", "eth1", 42)
        assert not Path(wire.load_egress_bpf.call_args.args[2]).exists()
        assert bitflip.detach("spine", "eth1")
    wire.delete_egress_filter.assert_called_once_with("veth123", 10)
    wire.add_clsact.assert_not_called()
    wire.delete_clsact.assert_not_called()


@pytest.mark.parametrize(
    "backend,redirect",
    [("kathara", "veth456"), ("kathara", "unknown"), ("containerlab", "veth456")],
)
def test_classifier_refuses_conflicting_egress_or_unexpected_redirect(
    backend: str,
    redirect: str,
) -> None:
    bitflip = SwitchNamespaceBitflip(SimpleNamespace(), backend)
    wire = MagicMock()
    wire.egress_dev.return_value = "veth123"
    wire.wire_partner.return_value = "veth456"
    wire.ingress_redirect.return_value = redirect
    wire.egress_filters.return_value = (
        '[{"kind":"bpf","pref":10},{"kind":"bpf","pref":10,'
        '"options":{"bpf_name":"foreign.o:[classifier]"}}]'
    )
    with patch.object(bpf, "HostTcController", return_value=wire):
        with pytest.raises(RuntimeCapabilityError):
            bitflip.attach("spine", "eth1", 42)
        assert not bitflip.attached("spine", "eth1")
        assert bitflip.detach("spine", "eth1")
    wire.delete_egress_filter.assert_not_called()
    wire.delete_clsact.assert_not_called()
