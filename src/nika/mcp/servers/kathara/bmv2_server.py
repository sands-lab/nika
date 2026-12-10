"""MCP tools for live BMv2 / P4Runtime access."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import get_lab_name
from nika.service.kathara import KatharaBMv2API

mcp = FastMCP("kathara_bmv2_mcp_server")


@mcp.tool()
def p4rt_exec(args: str) -> str:
    """Query live switch state with probe, read, read-table or counters. Use --help for arguments."""
    return KatharaBMv2API(lab_name=get_lab_name()).p4rt_exec(args)


@mcp.tool()
def lb_get_state(gateway: str, limit: int = 10, offset: int = 0) -> str:
    """Read the gateway learner's configuration, connection counts, and recent pool updates."""
    from nika.mcp.session_context import get_lab_runtime, get_session_meta
    from nika.problems.rca.inventory import load_session_offline_net_env

    env = load_session_offline_net_env(get_session_meta())
    if gateway not in getattr(getattr(env, "model", None), "gateways", ()):
        raise ValueError("Select a gateway with an LB management endpoint")
    import json
    from nika.service.lab.checked_exec import checked_exec

    if not 1 <= limit <= 20 or offset < 0:
        raise ValueError("Supply limit 1..20 and a nonnegative offset")
    execute = get_lab_runtime().exec
    state = json.loads(
        checked_exec(execute, gateway, "cat /var/lib/lb-agent/status.json", timeout=5)
    )
    state["configuration"] = json.loads(
        checked_exec(execute, gateway, "cat /etc/lb-agent/config.json", timeout=5)
    )
    log = checked_exec(execute, gateway, "tail -200 /tmp/lb-agent.log", timeout=5)
    rows = [
        line
        for line in reversed(log.splitlines())
        if any(
            event in line
            for event in ("pool update", "backend reset", "lb_conn_table full")
        )
    ]
    state["update_events"] = rows[offset : offset + limit]
    state["update_events_next_offset"] = (
        offset + limit if offset + limit < len(rows) else None
    )
    return json.dumps(state)


@mcp.tool()
def bmv2_get_ports(switch: str, interface: str | None = None) -> str:
    """Read BMv2 port bindings, carrier state, MTUs, and interface counters."""
    import json
    from nika.mcp.session_context import get_lab_runtime, get_session_meta
    from nika.problems.rca.inventory import load_session_offline_net_env

    env = load_session_offline_net_env(get_session_meta())
    if switch not in env.bmv2_switches:
        raise ValueError("Select a declared BMv2 switch")
    ports = env.model.ports[switch]
    if interface is not None:
        ports = [port for port in ports if port.name == interface]
        if not ports:
            raise ValueError("Select a declared data interface")
    from nika.service.lab.checked_exec import checked_exec

    output = checked_exec(
        get_lab_runtime().exec, switch, "ip -j -s link show", timeout=5
    )
    try:
        rows = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid interface-state JSON from {switch}: {output[:200]!r}"
        ) from exc
    interfaces = {row["ifname"].split("@")[0]: row for row in rows}
    return json.dumps(
        {
            "switch": switch,
            "ports": [
                {
                    "port": port.bmv2_port,
                    "interface": port.name,
                    "state": {
                        key: interfaces.get(port.name, {}).get(key)
                        for key in ("operstate", "mtu", "flags", "stats64")
                    },
                }
                for port in ports
            ],
        }
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
