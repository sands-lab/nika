"""Compare Linux IPv4 forwarding tables across Firecracker restores.

Set NIKA_FIRECRACKER_VERIFY_FIB=1 to capture and compare router digests.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from pathlib import Path
from typing import Any

from nika.firecracker.base import GUEST_REPO
from nika.firecracker.vmm import guest_exec

FIB_DIGEST_VERSION = 1


def fib_verification_enabled() -> bool:
    return os.environ.get("NIKA_FIRECRACKER_VERIFY_FIB") == "1"


def linux_fib_digest(routes: list[dict], nexthops: list[dict]) -> str:
    """Hash IPv4 routes and their nexthops, ignoring expiry counters and dump order."""
    by_id = {row["id"]: row for row in nexthops}
    referenced = {}
    pending = {row["nhid"] for row in routes if "nhid" in row}
    while pending:
        hop_id = pending.pop()
        hop = by_id.get(hop_id)
        if hop is None:
            raise ValueError(f"Nexthop {hop_id} is missing from the kernel dump")
        referenced[hop_id] = hop
        pending.update(member["id"] for member in hop.get("group", []))
        pending.difference_update(referenced)
    return hashlib.sha256(
        json.dumps(
            [
                sorted(
                    json.dumps(
                        {key: value for key, value in row.items() if key != "expires"},
                        sort_keys=True,
                    )
                    for row in rows
                )
                for rows in (routes, referenced.values())
            ]
        ).encode()
    ).hexdigest()


def handle_session_fib(session_id: str) -> dict[str, Any]:
    """Read IPv4 kernel FIBs from supported routers in a running guest session."""
    from nika.execution.session_close import session_net_env
    from nika.net_env.routing.fib import LINUX_FIB_COMMAND
    from nika.runtime.spec import NodeRole
    from nika.utils.parallel import bounded_parallel_map
    from nika.utils.session_store import SessionStore

    meta = SessionStore().get_session(session_id)
    if meta.get("status") != "running":
        raise ValueError(f"Session '{session_id}' is not running.")
    net_env = session_net_env(meta)
    routers = sorted(
        node
        for node, identity in net_env.machine_identities.items()
        if identity.role is NodeRole.ROUTER
        and "linux" in identity.capabilities
        and {"frr", "sonic"}.intersection(identity.capabilities)
    )
    if not routers:
        return {"status": "unsupported", "reason": "No supported Linux routers"}
    runtime = net_env.get_runtime()

    def read(node: str) -> tuple[str, str]:
        def records(command: str) -> list[dict]:
            output = runtime.exec(node, command, timeout=10)
            payload = json.loads(output)
            if not isinstance(payload, list) or not all(
                isinstance(row, dict) for row in payload
            ):
                raise ValueError("Expected a JSON list of route or nexthop records")
            return payload

        try:
            routes = records(LINUX_FIB_COMMAND)
            nexthops = (
                records("ip -j nexthop show")
                if any("nhid" in row for row in routes)
                else []
            )
            return node, linux_fib_digest(routes, nexthops)
        except (RuntimeError, ValueError, OSError, KeyError) as exc:
            raise RuntimeError(f"Could not read IPv4 FIB from {node}: {exc}") from exc

    return {
        "status": "captured",
        "scope": "linux_ipv4",
        "digests": dict(bounded_parallel_map(read, routers)),
    }


def capture_guest_fib(uds: Path, session_id: str) -> dict[str, Any]:
    """Read the session's router tables over the VM's existing guest-exec channel."""
    script = (
        "import json, sys; from nika.firecracker.fib import handle_session_fib; "
        "print(json.dumps(handle_session_fib(sys.argv[1])))"
    )
    output = guest_exec(
        uds,
        f"cd {GUEST_REPO} && runuser -u ubuntu -g docker -- "
        "env NIKA_REMOTE_SERVER=1 .venv/bin/python "
        f"-c {shlex.quote(script)} {shlex.quote(session_id)}",
        timeout=180,
    )
    return json.loads(output.strip().splitlines()[-1])


def compare_fib(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    if before["status"] == after["status"] == "unsupported":
        return before
    expected, observed = before.get("digests", {}), after.get("digests", {})
    changed = sorted(
        node
        for node in expected.keys() | observed.keys()
        if expected.get(node) != observed.get(node)
    )
    return {
        "status": "mismatch" if changed else "match",
        "changed_routers": changed,
        "before": before,
        "after": after,
    }
