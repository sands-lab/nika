"""Device CLI commands, parsed and quoted before execution by MCP tools."""

from __future__ import annotations

import re
import shlex
from itertools import groupby

from nika.runtime.shared.execution import DEVICE_READ_TIMEOUT_MARKER

MAX_OUTPUT = 65536
COMMAND_TIMEOUT = 10

LINUX_DEVICE_PROGRAMS = frozenset(
    {
        "ip",
        "bridge",
        "tc",
        "nft",
        "ss",
        "ethtool",
        "wg",
        "conntrack",
        "ping",
        "traceroute",
    }
)
# Subcommands that read a file the device CLI then parses or echoes back.
_FILE_SUBCOMMANDS = {
    "wg": frozenset({"setconf", "addconf", "syncconf"}),
    "ovs-ofctl": frozenset(
        {
            "add-flows",
            "replace-flows",
            "diff-flows",
            "add-groups",
            "replace-groups",
            "bundle",
            "ofp-parse",
            "ofp-parse-pcap",
        }
    ),
}
# vtysh commands that start a shell or load a file into the configuration.
_VTYSH_ESCAPE = re.compile(r"\bstart-shell\b|(^|\n)\s*(do\s+)?copy\b", re.IGNORECASE)

# Summarize a complete table before applying the transport byte limit. Keep a
# bounded prefix of ordinary rows alongside the exact reply-port inventory.
_CONNTRACK_PROJECTION = r"""
{
    bytes += length($0) + 1
    if (length(rows) <= maximum) rows = rows $0 "\n"
    destination = port = ""; destinations = ports = 0
    for (i = 1; i <= NF; i++) {
        if ($i ~ /^dst=/ && ++destinations == 2) destination = substr($i, 5)
        if ($i ~ /^dport=/ && ++ports == 2) port = substr($i, 7)
    }
    if (destination != "" && port ~ /^[0-9]+$/ && port <= 65535) {
        addresses[destination] = 1
        occupied[destination, port + 0] = 1
    }
}
END {
    if (bytes <= maximum || length(addresses) == 0) {
        printf "%s", rows
        exit
    }
    for (address in addresses) {
        printf "REPLY_DST_PORTS %s [", address
        separator = ""
        for (port = 0; port <= 65535; port++) {
            if (!((address, port) in occupied)) continue
            first = port
            while ((address, port + 1) in occupied) port++
            printf "%s%d", separator, first
            if (port > first) printf "-%d", port
            separator = ","
        }
        print "]"
    }
    printf "%s", substr(rows, 1, retained)
}
"""


def words(command: str) -> list[str]:
    """Parse one device program; execution quotes every argument."""
    if not command or "\x00" in command:
        raise ValueError("A device command is required")
    tokens = shlex.split(command)
    if not tokens:
        raise ValueError("A device command is required")
    return tokens


def _abbreviates(token: str, word: str, minimum: int = 1) -> bool:
    """Whether *token* is an accepted abbreviation of *word*, as CLIs match it."""
    return minimum <= len(token) <= len(word) and word.startswith(token)


def _short_options(argv: list[str]) -> str:
    """Letters of the single-dash option clusters in a getopt-style argv."""
    return "".join(
        token[1:]
        for token in argv[1:]
        if token.startswith("-") and not token.startswith("--")
    )


def _long_option(argv: list[str], name: str, minimum: int) -> bool:
    return any(
        _abbreviates(token.split("=", 1)[0], name, minimum) for token in argv[1:]
    )


def _iproute2_option(argv: list[str], name: str, minimum: int) -> bool:
    """iproute2 accepts ``-opt`` or ``--opt`` and any abbreviation of it."""
    return any(
        _abbreviates(token[1:] if token.startswith("--") else token, name, minimum)
        for token in argv[1:]
    )


def _tc_object(args: list[str]) -> str:
    """The object ``tc`` dispatches on: its first argument after the options."""
    value_follows = False
    for token in args:
        if value_follows:
            value_follows = False
        elif token.startswith("-"):
            option = token[1:] if token.startswith("--") else token
            value_follows = _abbreviates(option, "-netns", 2)
        else:
            return token
    return ""


def reject_escapes(argv: list[str]) -> None:
    """Reject arguments that run another program or read a local file.

    Configuration changes stay allowed. Batch and input-file options, the
    ``exec`` forms of ``ip`` and ``tc``, and file-loading subcommands would
    turn the device CLI into a shell or a file reader.
    """
    program, args = argv[0], argv[1:]
    escapes = False
    if program in {"ip", "tc", "bridge"}:
        escapes = _iproute2_option(argv, "-batch", 2)
    if program == "ip":
        escapes = escapes or any(
            (_abbreviates(first, "netns", 3) or _abbreviates(first, "vrf"))
            and _abbreviates(second, "exec")
            for first, second in zip(args, args[1:])
        )
    elif program == "tc":
        escapes = (
            escapes
            or _abbreviates(_tc_object(args), "exec")
            or _iproute2_option(argv, "-cf", 3)
            or _iproute2_option(argv, "-conf", 4)
        )
    elif program == "nft":
        escapes = (
            bool(set(_short_options(argv)) & {"f", "I"})
            or _long_option(argv, "--file", 3)
            or _long_option(argv, "--includepath", 4)
            or any("include" in token.lower() for token in args)
        )
    elif program == "vtysh":
        escapes = (
            "f" in _short_options(argv)
            or _long_option(argv, "--inputfile", 4)
            or any(_VTYSH_ESCAPE.search(token) for token in args)
        )
    elif program == "ss":
        escapes = (
            bool(set(_short_options(argv)) & {"F", "D"})
            or _long_option(argv, "--filter", 4)
            or _long_option(argv, "--diag", 4)
        )
    elif program == "ethtool":
        escapes = any(token in {"-f", "--flash"} for token in args)
    elif program == "conntrack":
        escapes = "R" in _short_options(argv) or _long_option(argv, "--load-file", 4)
    elif program in _FILE_SUBCOMMANDS:
        escapes = any(token in _FILE_SUBCOMMANDS[program] for token in args)
    if escapes:
        raise ValueError(
            "Device commands cannot run other programs or read local files"
        )


def linux_device_argv(command: str) -> list[str]:
    """Parse a Linux network device CLI command, including configuration commands."""
    argv = words(command)
    if argv == ["iptables", "-S"] or argv[:2] == ["pgrep", "-a"] and len(argv) == 3:
        return argv
    if argv[0] not in LINUX_DEVICE_PROGRAMS:
        raise ValueError("Expected a Linux network device CLI program")
    reject_escapes(argv)
    return argv


def bounded_command(argv: list[str]) -> str:
    """Bound device-side runtime and bytes before the host API buffers output."""
    pipeline = f"{shlex.join(argv)} 2>&1"
    if argv[:2] == ["conntrack", "-L"]:
        from nika.mcp.tool_output import MAX_CHARS

        pipeline += (
            f" | awk -v maximum={MAX_OUTPUT} -v retained={MAX_CHARS} "
            f"{shlex.quote(_CONNTRACK_PROJECTION)}"
        )
    pipeline += f" | head -c {MAX_OUTPUT + 1}"
    return (
        f"timeout -s KILL {COMMAND_TIMEOUT} sh -c {shlex.quote(pipeline)}; "
        "_nika_read_status=$?; "
        'if [ "$_nika_read_status" -eq 137 ] || [ "$_nika_read_status" -eq 124 ]; '
        f"then printf '\n{DEVICE_READ_TIMEOUT_MARKER}\n'; fi"
    )


def device_read_supported(identity, argv: list[str]) -> bool:
    from nika.runtime.spec import NodeRole

    if identity is None or identity.role not in {NodeRole.ROUTER, NodeRole.SWITCH}:
        return False
    caps = set(identity.capabilities)
    if argv[0] in {"ovs-ofctl", "ovs-vsctl"}:
        return "ovs" in caps
    if argv[0] == "vtysh":
        return bool(caps & {"frr", "sonic"})
    if (argv == ["iptables", "-S"] or argv[:2] == ["pgrep", "-a"]) and "sonic" in caps:
        return True
    if identity.role == NodeRole.SWITCH and caps & {"bmv2", "ovs"}:
        return (
            "bmv2" in caps
            and argv == ["pgrep", "-a", "simple_switch"]
            or argv[:3] in (["tc", "qdisc", "show"], ["tc", "filter", "show"])
            or argv[:4] == ["tc", "-s", "qdisc", "show"]
        )
    return (
        identity.role == NodeRole.ROUTER
        and "linux" in caps
        and not caps
        & {
            "bmv2",
            "p4runtime",
            "ovs",
            "sonic",
            "srl",
            "nokia_srlinux",
            "iosxr",
            "routeros",
        }
    )


def require_device(host_name: str, argv: list[str]) -> None:
    from nika.mcp.session_context import get_session_meta
    from nika.problems.rca.inventory import load_session_offline_net_env

    env = load_session_offline_net_env(get_session_meta())
    if not device_read_supported(env.machine_identities.get(host_name), argv):
        raise ValueError("This tool requires a device with the declared capability")


def device_read_argv(command: str) -> tuple[str, list[str]]:
    argv = words(command)
    if argv[0] == "vtysh":
        reject_escapes(argv)
        return "frr", argv
    if argv[0] in {"ovs-ofctl", "ovs-vsctl"}:
        reject_escapes(argv)
        return "ovs", argv
    return "frr", linux_device_argv(command)


def conntrack_display(output: str) -> str:
    """Render session tuples compactly so a small NAT pool fits one observation."""
    from nika.mcp.tool_output import MAX_CHARS

    rows = []
    reply_ports: dict[str, set[int]] = {}
    for line in output.splitlines():
        tuples = re.findall(r"src=(\S+) dst=(\S+) sport=(\d+) dport=(\d+)", line)
        if len(tuples) != 2:
            rows.append(line)
            continue
        original, reply = tuples
        reply_ports.setdefault(reply[1], set()).add(int(reply[3]))
        state = re.search(
            r"\b(ESTABLISHED|SYN_SENT|SYN_RECV|TIME_WAIT|CLOSE|CLOSE_WAIT|FIN_WAIT|LAST_ACK)\b",
            line,
        )
        rows.append(
            f"{state[1] if state else 'TCP'} {original[0]}:{original[2]} -> {original[1]}:{original[3]} => {reply[1]}:{reply[3]}"
        )
    rendered = "\n".join(rows)
    if len(rendered) <= MAX_CHARS or any(
        line.startswith("REPLY_DST_PORTS ") for line in output.splitlines()
    ):
        return rendered
    summaries = []
    for address, ports in sorted(reply_ports.items()):
        ranges = []
        for _, group in groupby(
            enumerate(sorted(ports)), lambda pair: pair[1] - pair[0]
        ):
            run = [port for _, port in group]
            ranges.append(str(run[0]) if len(run) == 1 else f"{run[0]}-{run[-1]}")
        summaries.append(f"REPLY_DST_PORTS {address} [{','.join(ranges)}]")
    return "\n".join([*summaries, rendered])
