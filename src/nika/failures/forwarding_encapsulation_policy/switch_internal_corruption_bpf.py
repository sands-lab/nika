"""Controller-built eBPF injector for switch-internal packet corruption."""

from __future__ import annotations

import io
import json
import platform
import shlex
import subprocess
import tarfile
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from nika.config import runtime_dir
from nika.net_env.utils.kathara.docker_files.docker_images import (
    ensure_nika_docker_images,
    nika_image,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.shared.containers import docker_client
from nika.runtime.shared.host_tc import HostTcController

TC_BPF_IMAGE = nika_image("tc-bpf")
# platform.machine() -> libbpf __TARGET_ARCH_* suffix.
BPF_TARGET_ARCH = {"x86_64": "x86", "aarch64": "arm64"}
# ``tc filter show`` prints the object file name.
_OBJECT = "tc_egress"
_PRIO = 10


def _compiler(seed: int) -> list[str]:
    machine = platform.machine()
    return [
        "clang",
        "-O2",
        "-target",
        "bpf",
        f"-D__TARGET_ARCH_{BPF_TARGET_ARCH.get(machine, machine)}",
        f"-I/usr/include/{machine}-linux-gnu",
        f"-DSEED={seed}",
        "-c",
    ]


@lru_cache(maxsize=64)
def _local_object(source: bytes, seed: int) -> bytes | None:
    """Cache only the compiled bytes, never a lab handle or interface name."""
    try:
        version = subprocess.run(
            ["tc", "-V"], capture_output=True, check=True, timeout=5
        )
        if b"libbpf" not in version.stdout:
            return None
        return subprocess.run(
            [*_compiler(seed), "-x", "c", "-", "-o", "-"],
            input=source,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        # Local clang, the BPF target and Linux headers are all optional.
        return None


class SwitchEgressClassifier:
    """Attach the egress classifier on the controller-owned end facing the peer."""

    SOURCE = ""

    def __init__(self, runtime, backend: str = "kathara") -> None:
        self.runtime = runtime
        self._kathara = backend == "kathara"

    def attach(self, node: str, intf: str, seed: int) -> None:
        """Attach the classifier to the selected egress."""
        wire = HostTcController(self.runtime)
        dev = wire.egress_dev(node, intf)
        # Reuse a wire's ingress redirect. A plain bridge needs its own clsact.
        created = False
        if self._kathara:
            redirect = wire.ingress_redirect(dev)
            if redirect is None:
                wire.add_clsact(dev)
                created = True
            elif redirect != wire.wire_partner(dev):
                raise RuntimeCapabilityError(f"Unexpected ingress redirect on {dev}")
        if not created and any(
            item.get("pref") == _PRIO for item in self._egress_filters(wire, dev)
        ):
            raise RuntimeCapabilityError(f"Egress priority {_PRIO} is in use on {dev}")
        try:
            self._load(wire, dev, seed)
        except Exception:
            if created and not wire.egress_filters(dev).strip():
                self._remove_unused_clsact(wire, dev)
            raise

    @staticmethod
    def _remove_unused_clsact(wire: HostTcController, dev: str) -> None:
        if not wire.ingress_filters(dev).strip():
            wire.delete_clsact(dev)

    def _load(self, wire: HostTcController, dev: str, seed: int) -> None:
        source = Path(__file__).with_name(self.SOURCE)
        if not wire.uses_docker:
            obj = _local_object(source.read_bytes(), seed)
            if obj is not None:
                runtime_dir().mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=runtime_dir()) as directory:
                    path = Path(directory) / f"{_OBJECT}.o"
                    path.write_bytes(obj)
                    wire.load_egress_bpf(dev, _PRIO, str(path))
                return
        # A short-lived loader supplies both clang and tc on Docker-only hosts.
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.add(source, arcname=f"{_OBJECT}.c")
        ensure_nika_docker_images([TC_BPF_IMAGE])
        steps = [
            f"{shlex.join(_compiler(seed))} /tmp/{_OBJECT}.c -o /tmp/{_OBJECT}.o",
            f"tc filter replace dev {shlex.quote(dev)} egress prio {_PRIO} "
            f"bpf da obj /tmp/{_OBJECT}.o sec classifier",
        ]
        loader = docker_client().containers.create(
            TC_BPF_IMAGE,
            command=["sh", "-c", " && ".join(steps)],
            network_mode="host",
            privileged=True,
            labels={"nika.lab_name": self.runtime.lab_name},
        )
        try:
            loader.put_archive("/tmp", archive.getvalue())
            loader.start()
            status = loader.wait(timeout=60).get("StatusCode", 1)
            if status:
                output = loader.logs().decode(errors="replace").strip()
                raise RuntimeCapabilityError(
                    f"could not attach switch classifier on {dev}: {output}"
                )
        finally:
            loader.remove(force=True)

    def attached(self, node: str, intf: str) -> bool:
        wire = HostTcController(self.runtime)
        dev = wire.egress_dev(node, intf)
        return self._has_classifier(self._egress_filters(wire, dev))

    @staticmethod
    def _egress_filters(wire: HostTcController, dev: str) -> list[dict]:
        output = wire.egress_filters(dev, json=True)
        try:
            filters = json.loads(output)
        except ValueError as exc:
            raise RuntimeCapabilityError(
                f"Cannot read egress filters on {dev}: {output!r}"
            ) from exc
        if not isinstance(filters, list):
            raise RuntimeCapabilityError(f"Invalid egress filters on {dev}: {output!r}")
        return filters

    @staticmethod
    def _has_classifier(filters: list[dict]) -> bool:
        # tc emits a summary row for the priority and one row per program.
        # The summary alone cannot distinguish a foreign classifier.
        return any(
            item.get("kind") == "bpf"
            and item.get("pref") == _PRIO
            and item.get("options", {}).get("bpf_name") == f"{_OBJECT}.o:[classifier]"
            for item in filters
        )

    def detach(self, node: str, intf: str) -> bool:
        """Remove and verify the classifier on the same resolved host port."""
        wire = HostTcController(self.runtime)
        dev = wire.egress_dev(node, intf)
        if not self._has_classifier(self._egress_filters(wire, dev)):
            return True
        wire.delete_egress_filter(dev, _PRIO)
        remaining = self._egress_filters(wire, dev)
        if self._kathara and not remaining:
            self._remove_unused_clsact(wire, dev)
        return not self._has_classifier(remaining)


class SwitchNamespaceBitflip(SwitchEgressClassifier):
    SOURCE = "switch_internal_corruption.bpf.c"
