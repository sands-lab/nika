"""Run the pinned netlab compiler and collect per-node configuration text."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from collections.abc import Iterable
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import yaml

from nika.net_env.routing.bgp.policy import BgpPolicyTerm
from nika.net_env.synthesis.configuration import RouterConfigs

NETLAB_VERSION = "26.10"


def export_rules(
    prefixes: dict, terms: Iterable[BgpPolicyTerm], stem: str, *, start: int = 0
) -> list[dict]:
    """Bind each ordered export term to its own named IPv4 prefix set."""
    rules = []
    for index, term in enumerate(terms, start):
        name = f"{stem}{index}"
        prefixes[name] = [{"ipv4": term.prefix}]
        rules.append(
            {"action": "permit" if term.permit else "deny", "match": {"prefix": name}}
        )
    return rules


class _SrlLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [key.value for key, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate YAML fields in netlab SR Linux fragment")
        return super().construct_mapping(node, deep=deep)


def _plain_yaml(value: Any) -> Any:
    """Convert StrEnum values to plain str so yaml.safe_dump can represent them."""
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, dict):
        return {_plain_yaml(k): _plain_yaml(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain_yaml(v) for v in value]
    return value


def _run(directory: Path, command: list[str], log: str) -> None:
    result = subprocess.run(
        [sys.executable, *command],
        cwd=directory,
        env={k: v for k, v in os.environ.items() if not k.startswith("NETLAB_")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    (directory / log).write_text(result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError(f"netlab compilation failed; see {directory / log}")


def run_netlab(
    topology: dict, directory: Path, changes=()
) -> tuple[RouterConfigs, dict]:
    """Compile a topology offline and return node configs plus transformed data.

    FRR modules that netlab emits as Linux shell scripts, such as WireGuard
    tunnels, are returned in ``RouterConfigs.scripts`` instead of the FRR text.
    ``changes`` are :class:`~nika.net_env.synthesis.changes.DesignChange`
    objects rendered into the configs. The returned model excludes the
    changes to netlab's transformed model, so callers can check its sessions
    against their sketch; ``configs.model`` is the model the configs were
    rendered from.
    """
    from nika.net_env.synthesis.changes import apply_input_changes

    try:
        installed = version("networklab")
    except PackageNotFoundError as exc:
        raise RuntimeError(
            "Install the construction tool with uv sync --extra netlab"
        ) from exc
    if installed != NETLAB_VERSION:
        raise RuntimeError(f"Expected networklab=={NETLAB_VERSION}, found {installed}")

    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if any(change.kind == "discard_route" for change in changes):
        topology = apply_input_changes(copy.deepcopy(topology), changes)
    (directory / "topology.yml").write_text(
        yaml.safe_dump(_plain_yaml(topology), sort_keys=False)
    )
    create = ["-c", "from netsim.cli import main; main()", "create", "topology.yml"]
    model_changes = [c for c in changes if c.kind != "discard_route"]
    if not model_changes:
        _run(
            directory,
            [*create, "-o", "config", "-o", "json=transformed.json"],
            "netlab.log",
        )
    else:
        _run(
            directory,
            [*create, "-o", "pickle", "-o", "json=transformed.json"],
            "netlab.log",
        )
        (directory / "changes.json").write_text(
            json.dumps([c.model_dump(mode="json") for c in model_changes])
        )
        _run(
            directory,
            ["-m", "nika.net_env.synthesis.netlab_render", "changes.json"],
            "netlab-render.log",
        )

    transformed = json.loads((directory / "transformed.json").read_text())
    rendered = directory / "rendered.json"
    configs = RouterConfigs(
        model=json.loads(rendered.read_text()) if model_changes else transformed
    )
    for name, node in transformed["nodes"].items():
        root = directory / "node_files" / name
        modules = ["initial", *node["module"]]
        modules += node.get("config", [])
        if node["device"] == "srlinux":
            operations = []
            for module in modules:
                document = yaml.load((root / module).read_text(), Loader=_SrlLoader)
                if not isinstance(document, dict):
                    raise ValueError(f"Unsupported netlab SRL fragment {module!r}")
                for action, entries in document.items():
                    if action not in {"updates", "replace"}:
                        raise ValueError(
                            f"Unsupported netlab SRL operation {action!r} in {module!r}"
                        )
                    if not isinstance(entries, list):
                        raise ValueError(f"SRL {action} in {module!r} must be a list")
                    for entry in entries:
                        if not isinstance(entry, dict) or set(entry) != {
                            "path",
                            "value",
                        }:
                            raise ValueError(
                                "SR Linux operations must contain exactly path and value"
                            )
                        operations.append(
                            {
                                "operation": "update"
                                if action == "updates"
                                else "replace",
                                **entry,
                            }
                        )
            configs[name] = yaml.safe_dump({"operations": operations}, sort_keys=False)
            continue
        fragments = []
        for module in modules:
            fragment = (root / module).read_text()
            if (
                node["device"] == "frr"
                and module != "initial"
                and fragment.startswith("#!/bin/bash")
            ):
                configs.scripts.setdefault(name, {})[module] = fragment
                continue
            if node["device"] == "frr" and module == "initial":
                # Upstream packages FRR initial CLI in a shell heredoc. Extract
                # the literal CLI; NIKA already owns Linux interface creation.
                marker = "cat >/tmp/config <<CONFIG\n"
                if fragment.count(marker) != 1:
                    raise ValueError("Unsupported netlab FRR initial config envelope")
                fragment = fragment.split(marker)[1].split("\nCONFIG\n", 1)[0]
            if node["device"] == "routeros7" and module == "initial":
                # netlab 26.10 creates extra loopbacks as bridges but addresses
                # their settings through /interface/ethernet. RouterOS aborts
                # the import there; use the actual upstream-created object type.
                loopbacks = {
                    interface["ifname"]
                    for interface in node.get("interfaces", [])
                    if interface.get("type") == "loopback"
                }
                fragment = "\n".join(
                    line.replace(
                        "/interface/ethernet set ", "/interface/bridge set ", 1
                    )
                    if line.startswith("/interface/ethernet set ")
                    and line.rsplit(" ", 1)[-1] in loopbacks
                    else line
                    for line in fragment.splitlines()
                )
            if node["device"] == "routeros7" and module == "bgp":
                # netlab 26.10 uses three invalid community property spellings.
                # RouterOS Route Selection and Filters documents these names.
                fragment = (
                    fragment.replace("bgp-lrg-communities", "bgp-large-communities")
                    .replace("bgp-std-communities", "bgp-communities")
                    .replace(
                        "delete bgp-ext-communities wk;", "delete bgp-communities wk;"
                    )
                )
                if "local.address=loopback" in fragment:
                    source = node["loopback"]["ipv4"].split("/")[0]
                    fragment = fragment.replace(
                        "local.address=loopback", "local.address=" + source
                    )
            # 'do write' is an interactive persistence command, not startup CLI.
            fragments.append(
                "\n".join(
                    line for line in fragment.splitlines() if line.strip() != "do write"
                )
            )
        separator = "\n" if node["device"] == "routeros7" else "\n!\n"
        configs[name] = separator.join(fragments) + "\n"
    return configs, transformed
