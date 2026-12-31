"""IOS XR (XRd) IS-IS fault operations."""

from __future__ import annotations

import re
from collections.abc import Sequence

from nika.platforms.iosxr.fault_ops.base import IosxrFaultOpsBase


def parse_iosxr_isis_metric_style(config: str) -> str:
    """Return the configured IOS XR IS-IS metric style (default ``wide``)."""
    match = re.search(r"^\s*metric-style (\S+)", config, re.MULTILINE)
    return match[1] if match else "wide"


def parse_iosxr_isis_level(config: str) -> str:
    """Return the configured IOS XR IS-IS is-type (default ``level-1-2``)."""
    match = re.search(r"^\s*is-type (\S+)", config, re.MULTILINE)
    return match[1] if match else "level-1-2"


def parse_iosxr_isis_hello_authentication(config: str) -> dict[str, str]:
    """Read hello authentication on non-passive IOS XR IS-IS interfaces."""
    circuits: dict[str, str] = {}
    for match in re.finditer(
        r"^ interface (\S+)\n(.*?)(?=^ !|^!|\Z)", config, re.M | re.S
    ):
        interface, block = match.groups()
        if re.search(r"^  passive\s*$", block, re.M):
            continue
        auth = re.search(r"^  hello-password (\S+)", block, re.M)
        mode = auth[1] if auth else "none"
        circuits[interface] = "md5" if mode == "hmac-md5" else mode
    return circuits


class IosxrIsisMixin(IosxrFaultOpsBase):
    """IS-IS metric style, level, and hello authentication ops for IOS XR."""

    def _isis_config(self) -> tuple[str, str]:
        config = self._show("show running-config router isis")
        processes = re.findall(r"^router isis (\S+)$", config, re.M)
        if len(processes) != 1:
            raise ValueError(f"No single IS-IS process on {self.node!r}")
        return processes[0], config

    def isis_metric_style(self) -> str:
        _, cfg = self._isis_config()
        return parse_iosxr_isis_metric_style(cfg)

    def set_isis_metric_style(self, style: str) -> None:
        process, _ = self._isis_config()
        self._apply(
            f"router isis {process}",
            " address-family ipv4 unicast",
            f"  metric-style {style}",
            " !",
            "!",
        )

    def isis_level(self) -> str:
        _, cfg = self._isis_config()
        return parse_iosxr_isis_level(cfg)

    def set_isis_level(
        self, level: str, *, saved_config: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        del saved_config
        process, cfg = self._isis_config()
        lines = [f"router isis {process}", f" is-type {level}"]
        current = None
        for line in cfg.splitlines():
            if match := re.match(r"^ interface (\S+)$", line):
                current = match[1]
            elif current and re.match(r"^  circuit-type ", line):
                lines.extend(
                    [
                        f" interface {current}",
                        f"  circuit-type {level}",
                        " !",
                    ]
                )
                current = None
        lines.append("!")
        self._apply(*lines)
        return ()

    def isis_hello_authentication(self) -> dict[str, str]:
        _, config = self._isis_config()
        return parse_iosxr_isis_hello_authentication(config)

    def set_isis_hello_password(self, password: str | None) -> None:
        process, _ = self._isis_config()
        lines = [f"router isis {process}"]
        for interface in self.isis_hello_authentication():
            lines.extend(
                [
                    f" interface {interface}",
                    f"  hello-password hmac-md5 clear {password}"
                    if password
                    else "  no hello-password",
                    " !",
                ]
            )
        lines.append("!")
        self._apply(*lines)
