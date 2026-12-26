"""Shared FRR constants, config helpers, and pure protocol parsers."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterable
from typing import Any

from nika.platforms.exec_helpers import rewrite_saved_config_files

FRR_DIR = "/etc/frr"
FRR_CONF = f"{FRR_DIR}/frr.conf"
# Persist the running config without leaving a pre-fault copy; see frr_save_config.
FRR_SAVE_COMMAND = f"vtysh -c 'write memory' >/dev/null 2>&1; rm -f {FRR_DIR}/*.sav"

_BGP_BLOCK_RE = re.compile(r"^router bgp \d+(?: vrf \S+)?$")
_NEIGHBOR_RE = re.compile(
    r"^\s+neighbor (\S+) (?:interface (?:v6only )?)?remote-as \S+"
)
_ROUTER_LSA_SECTION_RE = re.compile(r"Router Link States \(Area ([\d.]+)")
_LSA_ROW_RE = re.compile(r"^(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\s+\d+\s+0x")


def frr_config_command(*lines: str) -> str:
    """One vtysh process that applies ``lines`` as a single configuration session.

    FRR 10 mgmtd commits every northbound change of a plain ``configure
    terminal`` on its own, so a multi-line change leaves a burst of commits
    milliseconds apart. A file-locked session stages the lines and applies
    them with one ``mgmt commit apply``, which is one commit-history entry like
    an operator's change.
    """
    parts = ["configure terminal file-lock", *lines, "mgmt commit apply", "end"]
    return "vtysh " + " ".join(f"-c {shlex.quote(part)}" for part in parts)


def frr_save_config(runtime: Any, device: str) -> None:
    """Persist the running config to ``frr.conf`` without leaving a pre-fault copy."""
    runtime.exec(device, FRR_SAVE_COMMAND)


def frr_rewrite_saved_configs(
    runtime: Any, devices: Iterable[str], timestamp: float
) -> None:
    """Recreate every device's saved FRR config files with one modification time."""
    rewrite_saved_config_files(runtime.exec, devices, FRR_DIR, "*.conf", timestamp)


def bgp_neighbors_by_instance(running_config: str) -> dict[str, list[str]]:
    """``router bgp`` block line -> neighbors (IP, interface, or peer group) with a remote AS."""
    blocks: dict[str, list[str]] = {}
    block = None
    for line in running_config.splitlines():
        if _BGP_BLOCK_RE.match(line):
            block = line
            blocks.setdefault(block, [])
        elif line and not line[0].isspace():
            block = None
        elif block and (match := _NEIGHBOR_RE.match(line)):
            if match[1] not in blocks[block]:
                blocks[block].append(match[1])
    return {key: value for key, value in blocks.items() if value}


def frr_bgp_established_peers(summary: str) -> set[str]:
    """Read established peer identities from FRR summary JSON or plain text.

    FRR columns: Neighbor V AS MsgRcvd MsgSent TblVer InQ OutQ Up/Down
    State/PfxRcd PfxSnt [Desc]. Established peers show a numeric PfxRcd;
    other sessions show their FSM state (Idle, Active, Connect, ...).
    Numbered and unnumbered (interface or hostname) neighbors both count.
    """
    if summary.lstrip().startswith("{"):
        try:
            families = json.loads(summary)
        except ValueError:
            return set()
        if not isinstance(families, dict):
            return set()
        return {
            peer
            for family in families.values()
            if isinstance(family, dict) and isinstance(family.get("peers"), dict)
            for peer, row in family["peers"].items()
            if isinstance(row, dict) and row.get("state") == "Established"
        }
    peers: set[str] = set()
    for line in summary.splitlines():
        fields = line.split()
        if len(fields) < 10 or fields[1] not in {"4", "6"}:
            continue
        if not fields[2].isdigit():
            continue
        state = fields[9]
        if state.isdigit() or state == "Established":
            peers.add(fields[0])
    return peers


def router_lsa_origins(database: str) -> dict[str, set[str]]:
    """Area -> advertising routers of its router-LSAs, from ``show ip ospf database``."""
    origins: dict[str, set[str]] = {}
    area = None
    for line in database.splitlines():
        if match := _ROUTER_LSA_SECTION_RE.search(line):
            area = match[1]
            origins.setdefault(area, set())
        elif "Link States" in line:
            area = None
        elif area and (match := _LSA_ROW_RE.match(line.strip())):
            origins[area].add(match[2])
    return origins


def parse_frr_isis_hello_authentication(config: str) -> dict[str, str]:
    """Read hello authentication on FRR circuits that send IS-IS hellos."""
    circuits: dict[str, str] = {}
    for match in re.finditer(
        r"^interface (\S+)[^\n]*\n(.*?)(?=^\S|\Z)", config, re.M | re.S
    ):
        interface, block = match.groups()
        if not re.search(r"^ ip router isis \S+", block, re.M):
            continue
        if re.search(r"^ isis passive\s*$", block, re.M):
            continue
        auth = re.search(r"^ isis password (\S+)", block, re.M)
        circuits[interface] = auth[1] if auth else "none"
    return circuits
