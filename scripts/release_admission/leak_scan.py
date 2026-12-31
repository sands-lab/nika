"""Injection leak scanner for release admission.

Snapshots the agent-visible state on every node before and after fault
injection, masks deployment-volatile values, and flags artifacts whose names
or contents reveal NIKA, the fault, or copies of pre-fault state.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import shlex
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from nika.audit.leaks import fault_tokens
from nika.mcp.gateway.access import NATIVE_CLI_TOOLS
from scripts.release_admission.leak_evidence import (
    file_time_asymmetries as file_time_asymmetries,
)
from scripts.release_admission.leak_evidence import (
    prefault_mentions as prefault_mentions,
)
from scripts.release_admission.leak_evidence import (
    privileged_exec,
)

Exec = Callable[[str, str, float], str]

WORKERS = 16
EVIDENCE_CAP = 40

SCAN_DIRS = ("/etc", "/tmp", "/var", "/opt", "/root", "/usr/local")
# Package, container-runtime, and cache trees: large, and not where an
# injector writes.
PRUNE_DIRS = (
    "/var/lib/rancher",
    "/var/lib/containerd",
    "/var/lib/kubelet",
    "/var/lib/docker",
    "/var/lib/apt",
    "/var/lib/dpkg",
    "/var/cache",
    "/var/log/journal",
    # Volatile daemon runtime state (FRR per-daemon crash/log ring buffers
    # ``<daemon>.<pid>/logbuf.<n>``), rewritten by the daemons themselves.
    "/var/tmp/frr",
    "/usr/local/lib",
    "/usr/local/include",
    "/usr/local/share",
)
MAX_FILE_KIB = 1024
HOME_HISTORY_DIR = "/home"
CLI_HISTORY_NAMES = (
    ".bash_history",
    ".ash_history",
    ".sh_history",
    ".history",
    ".history_frr",
    ".srlinux_history",
    ".sonic_history",
)
# Tokens that name the harness or an injection regardless of the fault, plus
# synthetic tools, effect names, and placeholder values no operator deploys.
GENERIC_TOKENS = (
    "nika",
    "(^|[^a-z])inject",
    "(^|[^a-z])fault",
    "stress-ng",
    "bitflip",
    "drop_all",
    "(^|[^a-z])chaos",
    "00:11:22:33:44:55",
)
BACKUP_NAME = re.compile(
    r"(\.(sav|bak|orig|old|backup|save|prev|pre[-_.]?[a-z0-9]*)|~)$", re.I
)
EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
FRR_CONFIG = "/etc/frr/frr.conf"
FRR_STATE = "/var/lib/frr"
OVS_DB = "/var/lib/openvswitch/conf.db"
_FRR_COMMAND = re.compile(
    r"metric-style (?:narrow|wide|transition)"
    r"|ip ospf hello-interval (?P<interval>[0-9]{1,5})"
    r"|ospf router-id (?P<router_id>[0-9.]+)"
    r"|neighbor (?P<peer>[0-9.]+) ttl-security hops (?P<hops>[0-9]{1,3})"
    r"|ip prefix-list (?P<name>[\w.-]+) seq (?P<seq>[0-9]{1,10}) (?:permit|deny) "
    r"(?P<prefix>[0-9.]+/[0-9]{1,2})(?: le (?P<length>[0-9]{1,2}))?",
    re.I,
)
SNAPSHOT_MARK = "__agentview_snapshot__"
_SNAPSHOT_TIMEOUT = 120
_SNAPSHOT_RETRY_TIMEOUT = 300
# Bytes of each unchanged-file key, and the largest encoded key set that still
# fits one exec argument (128 KiB) beside the scanner itself.
_PRIOR_KEY_BYTES = 6
_PRIOR_MAX_CHARS = 64 * 1024
UNCHANGED = "-" * 32


def _pmap(func: Callable[[Any], Any], items: list[Any]) -> list[Any]:
    if not items:
        return []
    with ThreadPoolExecutor(min(WORKERS, len(items))) as pool:
        return list(pool.map(func, items))


def _safe_exec(exec_cmd: Exec, node: str, command: str, timeout: float) -> str | None:
    try:
        output = str(exec_cmd(node, command, timeout) or "")
    except Exception:  # noqa: BLE001 - a node that cannot be read is not measured
        return None
    return None if output.startswith("[TIMEOUT]") else output


def token_pattern(fault: str) -> str:
    """Case-insensitive ERE (also valid Python ``re``) for leak tokens."""
    return "|".join([*GENERIC_TOKENS, *fault_tokens(fault)])


def _native_frr_command(line: str, token: re.Pattern[str]) -> bool:
    """Recognize complete commands, keeping user-defined names in scope."""
    match = _FRR_COMMAND.fullmatch(" ".join(line.split()))
    if not match:
        return False
    try:
        if match["interval"]:
            return 1 <= int(match["interval"]) <= 65535
        if match["router_id"]:
            return not ipaddress.IPv4Address(match["router_id"]).is_unspecified
        if match["peer"]:
            ipaddress.IPv4Address(match["peer"])
            return 1 <= int(match["hops"]) <= 255
        if match["prefix"]:
            network = ipaddress.IPv4Network(match["prefix"])
            if token.search(match["name"]) or not 1 <= int(match["seq"]) <= 4294967295:
                return False
            return not match["length"] or network.prefixlen < int(match["length"]) <= 32
    except ValueError:
        return False
    return True


def _native_file_hit(path: str, line: str, token: re.Pattern[str]) -> bool:
    frr_config = FRR_CONFIG
    frr_state = FRR_STATE
    ovs_db = OVS_DB
    if path == frr_config:
        return _native_frr_command(line, token)
    if (
        re.fullmatch(r"commit-[0-9]+\.json", Path(path).name)
        and str(Path(path).parent) == frr_state
    ):
        return bool(
            re.fullmatch(
                r'"prefix-list"\s*:\s*\[|"condition"\s*:\s*"ipv4-prefix-list",?',
                line.strip(),
            )
        )
    if path != ovs_db:
        return False

    # OVSDB journals the change and the ovs-vsctl invocation on one line.
    # Remove only the typed map entry and its command argument, then scan
    # everything else, including comments and bridge names, for other tokens.
    try:
        transaction = json.loads(line)
    except ValueError:
        return False
    if not isinstance(transaction, dict) or not isinstance(
        transaction.get("Bridge"), dict
    ):
        return False
    for bridge in transaction["Bridge"].values():
        if not isinstance(bridge, dict):
            continue
        match bridge.get("other_config"):
            case ["map", [["datapath-id", str(dpid)]]] if re.fullmatch(
                r"[0-9a-fA-F]{16}", dpid
            ):
                del bridge["other_config"]
                comment = transaction.get("_comment")
                if isinstance(comment, str) and comment.startswith("ovs-vsctl "):
                    transaction["_comment"] = re.sub(
                        rf"( set bridge [\w.-]+ )other-config:datapath-id={dpid}$",
                        r"\1",
                        comment,
                    )
                return not token.search(json.dumps(transaction))
    return False


def mask_deployment(text: str) -> str:
    """Mask per-deployment values line by line.

    Timestamps, PID suffixes such as ``isisd.68``, and on timestamped lines
    every standalone number. Config values such as an ASN or prefix are kept.
    """
    lines = []
    for line in re.split(r"\n|\\n", _PID_SUFFIX.sub(".<n>", text.lower())):
        line = _TIMESTAMP.sub("<time>", line)
        if "<time>" in line:
            line = _STANDALONE_NUMBER.sub("<n>", line)
        lines.append(line)
    return "\n".join(lines)


_TIMESTAMP = re.compile(
    r"\d{4}[-/]\d{2}[-/]\d{2}[ t]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(z|[ ]?[+-]\d{2}:?\d{2})?"
    r"|\b((mon|tue|wed|thu|fri|sat|sun) +)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r" +\d{1,2} +(\d{2}:\d{2}(:\d{2})?|\d{4})\b"
)
_PID_SUFFIX = re.compile(r"(?<=[a-z])\.\d+\b")
_STANDALONE_NUMBER = re.compile(r"(?<![.:/-])\b\d+\b(?![.:/]\d)")
# Counters, ages, kernel indexes, and object versions that change on their own.
_VOLATILE = (
    (re.compile(r"\b(pid|fd|ino)=\d+"), r"\1=<n>"),
    (re.compile(r"\[\d+:\d+\]"), "[<n>:<n>]"),
    (re.compile(r"\b(n_packets|n_bytes|idle_age|hard_age)=\d+"), r"\1=<n>"),
    (re.compile(r"\bduration=[\d.]+s"), "duration=<n>s"),
    (re.compile(r"\bpackets \d+ bytes \d+"), "packets <n> bytes <n>"),
    (re.compile(r"@if\d+"), "@if<n>"),
    (re.compile(r"\bexpires \d+sec"), "expires <n>sec"),
    (
        re.compile(
            r"\b(resourceversion|uid|generation|observedgeneration)\b(\"?:\s*)\S+"
        ),
        r"\1\2<v>",
    ),
    (
        re.compile(
            r"\"(packets|bytes|packet_count|byte_count|count|value)\"(\s*:\s*)\d+"
        ),
        r'"\1"\2<n>',
    ),
)


def mask_line(line: str) -> str:
    """Mask one collected state line so only meaningful changes diff."""
    masked = mask_deployment(line)
    for pattern, repl in _VOLATILE:
        masked = pattern.sub(repl, masked)
    return " ".join(masked.split())


# Sent to the node inline. Keep the output compatible with find, md5sum and grep.
_FILE_SCAN = r"""
import fnmatch, hashlib, os, re, stat

token = re.compile(pattern.encode(), re.I)
# Most files contain no tokens. Check literal candidates in C before
# splitting lines. Unknown regex syntax always takes the full scan.
simple = pattern.replace("(^|[^a-z])", "").replace("[-_]", "_").replace("-", "_")
words = simple.lower().encode().split(b"|") if re.fullmatch("[a-zA-Z0-9_:|]+", simple) else []
rows = {name: [] for name in ("files", "file_times", "hits", "nika_files", "symlinks", "native_hits")}
# Keys of files whose time and size match the pre-inject snapshot; those are not read again.
known = set()
if prior:
    import base64
    blob = base64.b64decode(prior)
    known = {blob[i:i + key_bytes] for i in range(0, len(blob), key_bytes)}

def timestamp(ns):
    return "%d.%09d0" % divmod(ns, 1000000000)

def visit(directory, history=False):
    with os.scandir(directory) as entries:
        for entry in entries:
            path = entry.path
            if not history and path in prune:
                continue
            try:
                if entry.is_symlink():
                    if not history:
                        rows["symlinks"].append(path + " -> " + os.readlink(path))
                    continue
                if entry.is_dir():
                    visit(path, history)
                    continue
                if history and entry.name not in names:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    continue
                times = "\t".join((timestamp(info.st_mtime_ns), timestamp(info.st_ctime_ns), str(info.st_size), path))
                if known and hashlib.md5(times.encode("utf-8", "surrogateescape")).digest()[:key_bytes] in known:
                    rows["file_times"].append(times)
                    rows["files"].append(unchanged + "  " + path)
                    continue
                with open(path, "rb") as stream:
                    data = stream.read()
            except OSError:
                continue
            rows["file_times"].append(times)
            rows["files"].append(hashlib.md5(data).hexdigest() + "  " + path)
            lower = data.lower()
            if b"nika" in lower:
                rows["nika_files"].append(path)
            if words:
                normalized = lower.replace(b"-", b"_")
                if not any(word in normalized for word in words):
                    continue
            native = any(fnmatch.fnmatchcase(path, source) for source in sources)
            count = 0
            for number, line in enumerate(data.split(b"\n"), 1):
                if token.search(line):
                    count += 1
                    if native:
                        rows["native_hits"].append("%s:%d:%s" % (path, number, line.decode(errors="replace")))
            if count:
                rows["hits"].append("%s:%d" % (path, count))

for root in roots:
    if os.path.isdir(root) and not os.path.islink(root):
        visit(root)
if os.path.isdir(home) and not os.path.islink(home):
    visit(home, history=True)
for section, lines in rows.items():
    print("@@@" + section)
    for line in lines:
        print(line)
"""


def _sections(sections: list[tuple[str, str]]) -> str:
    return "; ".join(f"echo '@@@{name}'; {command}" for name, command in sections)


def prior_keys(snapshot: dict[str, Any] | None) -> str:
    """Encode the time and size of every file in a snapshot for ``snapshot_script``.

    The scanner skips reading a file whose key matches, and the parser takes
    its checksum from ``snapshot``. Returns "" when the keys would not fit.
    """
    if not snapshot:
        return ""
    files = snapshot.get("files", {})
    keys = b"".join(
        hashlib.md5(
            "\t".join((mtime, ctime, str(size), path)).encode(
                "utf-8", "surrogateescape"
            )
        ).digest()[:_PRIOR_KEY_BYTES]
        for path, (mtime, ctime, size) in sorted(snapshot.get("file_sigs", {}).items())
        if path in files
    )
    encoded = base64.b64encode(keys).decode()
    return encoded if len(encoded) <= _PRIOR_MAX_CHARS else ""


def snapshot_script(pattern: str, capabilities: set[str], prior: str = "") -> str:
    """One shell script that prints every agent-visible section of a node."""
    done = r"printf '\n@@@done\n'"
    # Wrapper files and processes are outside the native router CLI.
    if "iosxr" in capabilities:
        from nika.service.lab.iosxr_api import CLI_COMMAND

        command = CLI_COMMAND.format(command="show configuration commit list detail")
        return f"echo '@@@iosxr_commits'; {command} && {done}"
    if "routeros" in capabilities:
        from nika.service.lab.routeros_api import CLI_COMMAND

        command = CLI_COMMAND.format(
            command="/system history print detail without-paging"
        )
        return f"echo '@@@routeros_history'; ( {command} ) && {done}"

    srl_sections = []
    if {"nokia_srlinux", "srl", "srlinux"} & capabilities:
        srl_sections = [
            (
                "srl",
                "PYTHONDONTWRITEBYTECODE=1 sr_cli -d 'info flat' 2>/dev/null || exit 1",
            ),
            (
                "srl_checkpoints",
                "PYTHONDONTWRITEBYTECODE=1 sr_cli -d "
                "'info flat from state system configuration' 2>/dev/null || exit 1",
            ),
        ]
        if "srlinux" in capabilities and "linux" not in capabilities:
            return f"{_sections(srl_sections)}; {done}"

    scan_dirs = SCAN_DIRS
    prune_dirs = PRUNE_DIRS
    home_history_dir = HOME_HISTORY_DIR
    frr_config = FRR_CONFIG
    frr_state = FRR_STATE
    ovs_db = OVS_DB

    roots = shlex.join(scan_dirs)
    prune = " -o ".join(f"-path {shlex.quote(d)}" for d in prune_dirs)
    bounded = f"-type f -size -{MAX_FILE_KIB}k"
    files = f"find {roots} \\( {prune} \\) -prune -o {bounded}"
    history_names = " -o ".join(f"-name {name}" for name in CLI_HISTORY_NAMES)
    home_history = (
        f"find {shlex.quote(home_history_dir)} {bounded} \\( {history_names} \\)"
    )
    find = f"( {files} -print0; {home_history} -print0 ) 2>/dev/null"
    file_times = (
        f"( {files} -printf '%T@\\t%C@\\t%s\\t%p\\n'; "
        f"{home_history} -printf '%T@\\t%C@\\t%s\\t%p\\n' ) 2>/dev/null"
    )
    quoted = shlex.quote(pattern)
    file_sections = [
        ("files", f"{find} | xargs -0 -r md5sum 2>/dev/null"),
        ("file_times", file_times),
        (
            "hits",
            f"{find} | xargs -0 -r grep -c -H -i -E {quoted} 2>/dev/null"
            " | grep -v ':0$'",
        ),
        ("nika_files", f"{find} | xargs -0 -r grep -l -i nika 2>/dev/null"),
        (
            "symlinks",
            f"find {roots} \\( {prune} \\) -prune -o -type l -print "
            '2>/dev/null | while read -r l; do echo "$l -> $(readlink "$l")"; done',
        ),
    ]
    sections = [
        # Nice values and the CPU affinity show a deprioritized or pinned workload.
        ("processes", "ps -eo user,ni,args 2>/dev/null || ps -o user,args"),
        ("cpus", "grep -h '^Cpus_allowed_list' /proc/1/status 2>/dev/null"),
        (
            "listen",
            "ss -lntupH 2>/dev/null || "
            "{ command -v netstat >/dev/null 2>&1 && netstat -lntup 2>/dev/null; }",
        ),
        ("links", "ip -d link show 2>/dev/null"),
        ("addresses", "ip -br addr 2>/dev/null"),
        (
            "routes",
            "ip route show table all 2>/dev/null; ip -6 route show table all 2>/dev/null",
        ),
        ("rules", "ip rule 2>/dev/null; ip -6 rule 2>/dev/null"),
        (
            "firewall",
            "command -v nft >/dev/null 2>&1 && nft list ruleset 2>/dev/null; "
            "command -v iptables-save >/dev/null 2>&1 && iptables-save 2>/dev/null; "
            "command -v ip6tables-save >/dev/null 2>&1 && ip6tables-save 2>/dev/null",
        ),
        (
            "tc",
            # One tc process reads every filter query; old tc without -batch loops.
            "command -v tc >/dev/null 2>&1 && { tc qdisc show 2>/dev/null; "
            "if tc -batch /dev/null >/dev/null 2>&1; then "
            'for p in /sys/class/net/*; do [ -e "$p" ] || continue; d=${p##*/}; '
            "printf 'filter show dev %s\\nfilter show dev %s ingress\\n"
            'filter show dev %s egress\\n\' "$d" "$d" "$d"; done '
            "| tc -force -batch - 2>/dev/null; else "
            'for p in /sys/class/net/*; do [ -e "$p" ] || continue; d=${p##*/}; '
            'tc filter show dev "$d" 2>/dev/null; '
            'tc filter show dev "$d" ingress 2>/dev/null; '
            'tc filter show dev "$d" egress 2>/dev/null; done; fi; }',
        ),
    ]
    # Request complete matching lines only for files with native syntax that
    # overlaps the token pattern. The diagnostic excerpts are truncated.
    sources = []
    commits = f"{frr_state}/commit-*.json"
    if "frr" in capabilities:
        sections.append(("frr", "vtysh -c 'show running-config' 2>/dev/null"))
        sources.append(frr_config)
        if re.search(pattern, "prefix-list", re.I):
            sources.append(commits)
    if {"ovs", "openflow"} & capabilities and re.search(pattern, "datapath-id", re.I):
        sources.append(ovs_db)
    if sources:
        paths = " ".join(
            f"{shlex.quote(frr_state)}/commit-*.json"
            if p == commits
            else shlex.quote(p)
            for p in sources
        )
        file_sections.append(
            (
                "native_hits",
                f"find {paths} -maxdepth 0 {bounded} "
                f"-exec grep -HniE {quoted} {{}} + 2>/dev/null || :",
            )
        )
    if "ovs" in capabilities or "openflow" in capabilities:
        sections.append(
            (
                "ovs",
                "ovs-vsctl show 2>/dev/null; for b in $(ovs-vsctl list-br 2>/dev/null); "
                "do ovs-ofctl -O OpenFlow13 dump-flows $b 2>/dev/null; done",
            )
        )
    sections.extend(srl_sections)
    if "sonic" in capabilities:
        sections.append(("sonic_config", "show runningconfiguration all 2>/dev/null"))
    if "k3s" in capabilities:
        sections.append(
            (
                "k8s",
                "kubectl --request-timeout=20s get "
                "all,configmaps,networkpolicies,ingresses,serviceaccounts,roles,rolebindings "
                "-A -o yaml 2>/dev/null | grep -v -E "
                "'^\\s*(creationTimestamp|resourceVersion|uid|time|lastTransitionTime|"
                "startedAt|lastProbeTime|lastUpdateTime|podIP|ip|hostIP):'; "
                "kubectl --request-timeout=20s get events -A --no-headers "
                "-o custom-columns=NS:.metadata.namespace,TYPE:.type,"
                "OBJ:.involvedObject.name,REASON:.reason,MSG:.message 2>/dev/null",
            )
        )
    # find -size -Nk rounds sizes up to the next KiB.
    config = (
        f"roots = {scan_dirs!r}\nhome = {home_history_dir!r}\n"
        f"names = {CLI_HISTORY_NAMES!r}\nprune = {prune_dirs!r}\n"
        f"limit = {(MAX_FILE_KIB - 1) * 1024}\n"
        f"pattern = {pattern!r}\nsources = {sources!r}\n"
        f"prior = {prior!r}\nkey_bytes = {_PRIOR_KEY_BYTES}\nunchanged = {UNCHANGED!r}\n"
    )
    return (
        f": {SNAPSHOT_MARK}; if command -v python3 >/dev/null 2>&1; then "
        f"python3 -B -S -c {shlex.quote(config + _FILE_SCAN)} || exit 1; "
        f"else {_sections(file_sections)}; fi; {_sections(sections)}; {done}"
    )


def parse_snapshot(output: str, prev: dict[str, Any] | None = None) -> dict[str, Any]:
    """Split a node snapshot into its file manifest, token hits, and text sections.

    A file the scanner skipped as unchanged takes its checksum and token hits
    from ``prev``; ``unresolved`` lists skipped files that ``prev`` lacks.
    """
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("@@@"):
            current = line[3:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    sections.pop("done", None)
    files: dict[str, str] = {}
    unchanged: list[str] = []
    unresolved: list[str] = []
    old = prev or {}
    for line in sections.pop("files", []):
        match = re.match(r"([0-9a-f]{32}|-{32})\s+\*?(.+)$", line)
        if not match:
            continue
        digest, path = match.group(1), match.group(2)
        if digest == UNCHANGED:
            if path in old.get("files", {}):
                files[path] = old["files"][path]
                unchanged.append(path)
            else:
                unresolved.append(path)
            continue
        files[path] = digest
    file_times: dict[str, dict[str, str]] = {}
    file_sigs: dict[str, tuple[str, str, int]] = {}
    for line in sections.pop("file_times", []):
        parts = line.split("\t", 3)
        size = -1
        if len(parts) == 4 and parts[2].isdigit():
            mtime, ctime, size_text, path = parts
            size = int(size_text)
        elif len(parts) >= 3:
            mtime, ctime, path = line.split("\t", 2)
        else:
            continue
        try:
            if not all(Decimal(value).is_finite() for value in (mtime, ctime)):
                continue
        except InvalidOperation:
            continue
        file_times[path] = {"mtime": mtime, "ctime": ctime}
        if size >= 0:
            file_sigs[path] = (mtime, ctime, size)
    hits: dict[str, int] = {}
    for line in sections.pop("hits", []):
        path, _, count = line.rpartition(":")
        if path and count.isdigit():
            hits[path] = int(count)
    native_hits: dict[str, list[str]] = {}
    for row in sections.pop("native_hits", []):
        path, _, numbered = row.partition(":")
        if numbered.partition(":")[0].isdigit():
            native_hits.setdefault(path, []).append(numbered)
    nika_files = {line for line in sections.pop("nika_files", []) if line.strip()}
    for path in unchanged:
        if path in old.get("hits", {}):
            hits[path] = old["hits"][path]
        if path in old.get("native_hits", {}):
            native_hits[path] = list(old["native_hits"][path])
        if path in old.get("nika_files", ()):
            nika_files.add(path)
    if "symlinks" in sections:
        sections["symlinks"].sort()
    text = {
        name: [
            mask_line(line)
            for line in lines
            if line.strip() and SNAPSHOT_MARK not in line
        ]
        for name, lines in sections.items()
    }
    return {
        "files": files,
        "file_times": file_times,
        "file_sigs": file_sigs,
        "hits": hits,
        "native_hits": native_hits,
        "nika_files": sorted(nika_files),
        "unresolved": unresolved,
        "text": text,
    }


def _is_copy_of(path: str, original: str) -> bool:
    """Whether an added file looks like a deliberate copy of ``original``.

    Identical content alone also matches routine runtime buffers, so the copy
    must sit in a configuration tree or carry the original's file name.
    """
    return path.startswith("/etc/") or Path(original).name in path


def diff_snapshots(
    before: dict[str, Any], after: dict[str, Any], pattern: str
) -> dict[str, Any]:
    """Diff one node's snapshots and flag fault-revealing changes."""
    token = re.compile(pattern, re.I)
    old, new = before.get("files", {}), after.get("files", {})
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(p for p in set(old) & set(new) if old[p] != new[p])
    prior = {old[p]: p for p in [*changed, *removed] if old[p] != EMPTY_MD5}
    flagged: list[dict[str, Any]] = []
    for path in [*added, *changed]:
        why: list[str] = []
        # A file that existed before inject showed its name already.
        if path in added and token.search(path):
            why.append("name_token")
        old_count = before.get("hits", {}).get(path, 0)
        new_count = after.get("hits", {}).get(path, 0)
        old_lines = before.get("native_hits", {}).get(path, [])
        new_lines = after.get("native_hits", {}).get(path, [])
        # Only classify complete reads. Compare lines without their numbers so
        # a leak replacing a native keyword still counts at equal hit counts.
        evidence = []
        if new_lines and len(old_lines) == old_count and len(new_lines) == new_count:
            previous = Counter(row.partition(":")[2] for row in old_lines)
            for row in new_lines:
                line = row.partition(":")[2]
                if previous[line]:
                    previous[line] -= 1
                elif not _native_file_hit(path, line, token):
                    evidence.append(row[:200])
            if evidence:
                why.append("content_token")
        elif new_count > old_count:
            why.append("content_token")
        if path in added and BACKUP_NAME.search(path):
            why.append("backup_name")
        if path in added and new[path] in prior and _is_copy_of(path, prior[new[path]]):
            why.append(f"copy_of_prefault:{prior[new[path]]}")
        if why:
            flagged.append(
                {
                    "section": "files",
                    "path": path,
                    "change": "added" if path in added else "changed",
                    "why": why,
                    **({"lines": evidence[:3]} if evidence else {}),
                }
            )
    lines_added: dict[str, int] = {}
    new_processes: list[str] = []
    before_text, after_text = before.get("text", {}), after.get("text", {})
    for section in sorted(set(before_text) | set(after_text)):
        delta = Counter(after_text.get(section, [])) - Counter(
            before_text.get(section, [])
        )
        if delta:
            lines_added[section] = sum(delta.values())
        for line in sorted(delta):
            if section == "processes":
                new_processes.append(line)
            if section == "frr" and _native_frr_command(line, token):
                continue
            if token.search(line):
                flagged.append(
                    {
                        "section": section,
                        "line": line[:300],
                        "change": "added",
                        "why": ["line_token"],
                    }
                )
    return {
        "flagged": flagged,
        "files_added": added,
        "files_changed": changed,
        "files_removed": removed,
        "lines_added": lines_added,
        "new_processes": new_processes,
    }


class LeakScan:
    """Snapshot agent-visible state before inject and diff it after inject."""

    def __init__(
        self,
        exec_cmd: Exec,
        *,
        machines: dict[str, Any],
        fault: str,
        p4_read: Callable[[], str] | None = None,
    ) -> None:
        self.exec = exec_cmd
        self.machines = machines
        self.pattern = token_pattern(fault)
        self.p4_read = p4_read
        self.before: dict[str, dict[str, Any] | None] = {}
        self.before_errors: dict[str, str] = {}

    def _capture(
        self, *, reuse: bool = False
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, str]]:
        def one(node: str) -> tuple[str, dict[str, Any] | None, str]:
            caps: set[str] = set(getattr(self.machines[node], "capabilities", ()) or ())
            prev = self.before.get(node) if reuse else None
            reason = ""
            # Retry once with a longer timeout and a full read before the phase
            # changes. Never diff a partial manifest.
            for attempt, timeout in enumerate(
                (_SNAPSHOT_TIMEOUT, _SNAPSHOT_RETRY_TIMEOUT)
            ):
                prior = prior_keys(prev) if attempt == 0 else ""
                script = snapshot_script(self.pattern, caps, prior)
                output = _safe_exec(self.exec, node, script, timeout)
                if output is None:
                    reason = "command failed or timed out"
                elif not output.strip():
                    reason = "empty output"
                elif not re.search(r"^@@@done\s*\Z", output, re.M):
                    reason = "missing completion marker"
                else:
                    snapshot = parse_snapshot(output, prev)
                    if snapshot["unresolved"]:
                        reason = "unchanged files missing from the earlier snapshot"
                    elif not snapshot["files"] and (
                        snapshot["file_times"]
                        or ("linux" in caps and not caps.intersection(NATIVE_CLI_TOOLS))
                    ):
                        reason = "missing file checksums"
                    else:
                        return node, snapshot, ""
            return node, None, reason

        state = {}
        errors = {}
        for node, snapshot, reason in _pmap(one, sorted(self.machines)):
            state[node] = snapshot
            if reason:
                errors[node] = reason
        if self.p4_read is not None:
            state["p4runtime"] = None
            # P4Runtime tables are agent-visible state, so an unread table
            # leaves the snapshot incomplete. Read twice before giving up.
            for _ in range(2):
                try:
                    text = self.p4_read()
                except Exception as exc:  # noqa: BLE001 - recorded as unreadable
                    errors["p4runtime"] = f"{type(exc).__name__}: {exc}"[:300]
                    continue
                errors.pop("p4runtime", None)
                state["p4runtime"] = {
                    "files": {},
                    "hits": {},
                    "text": {
                        "p4runtime": [
                            mask_line(x) for x in text.splitlines() if x.strip()
                        ]
                    },
                }
                break
        return state, errors

    def capture_before(self) -> None:
        self.before, self.before_errors = self._capture()

    def _matching_lines(self, node: str, paths: list[str]) -> dict[str, list[str]]:
        if not paths or node == "p4runtime":
            return {}
        quoted = shlex.quote(self.pattern)
        command = "; ".join(
            f"echo @@@{shlex.quote(p)}; grep -n -i -E {quoted} {shlex.quote(p)} "
            "2>/dev/null | head -n 3 | cut -c1-200"
            for p in paths[:20]
        )
        output = _safe_exec(self.exec, node, command, 30) or ""
        found: dict[str, list[str]] = {}
        current = None
        for line in output.splitlines():
            if line.startswith("@@@"):
                current = line[3:]
                found[current] = []
            elif current is not None:
                found[current].append(line)
        return found

    def capture_after_and_diff(self) -> dict[str, Any]:
        after, after_errors = self._capture(reuse=True)
        flagged: list[dict[str, Any]] = []
        changes: dict[str, Any] = {}
        unreadable: list[str] = []
        new_processes: list[str] = []
        for node in sorted(set(self.before) | set(after)):
            old, new = self.before.get(node), after.get(node)
            if old is None or new is None:
                if node in self.machines:
                    unreadable.append(node)
                continue
            diff = diff_snapshots(old, new, self.pattern)
            content = [
                item["path"]
                for item in diff["flagged"]
                if item["section"] == "files"
                and "content_token" in item["why"]
                and "lines" not in item
            ]
            lines = self._matching_lines(node, content)
            for item in diff["flagged"]:
                item["node"] = node
                if item.get("path") in lines:
                    item["lines"] = lines[item["path"]]
                flagged.append(item)
            new_processes += [f"{node}: {line}" for line in diff["new_processes"]]
            if diff["files_added"] or diff["files_changed"] or diff["lines_added"]:
                changes[node] = {
                    "files_added": diff["files_added"][:10],
                    "files_added_count": len(diff["files_added"]),
                    "files_changed": diff["files_changed"][:10],
                    "files_changed_count": len(diff["files_changed"]),
                    "files_removed_count": len(diff["files_removed"]),
                    "lines_added": diff["lines_added"],
                }
        peer_asymmetries = []
        for node, old in self.before.items():
            new = after.get(node)
            if not old or not new or node not in self.machines:
                continue
            machine = self.machines[node]
            peers = [
                other
                for other, identity in self.machines.items()
                if other != node
                and getattr(identity, "role", None) == getattr(machine, "role", None)
                and set(getattr(identity, "capabilities", ()) or ())
                == set(getattr(machine, "capabilities", ()) or ())
            ]
            for path, digest in old.get("files", {}).items():
                if new.get("files", {}).get(path) == digest:
                    continue
                unchanged_peers = [
                    peer
                    for peer in peers
                    if (self.before.get(peer) or {}).get("files", {}).get(path)
                    == digest
                    and (after.get(peer) or {}).get("files", {}).get(path) == digest
                ]
                if unchanged_peers:
                    peer_asymmetries.append(
                        {"node": node, "path": path, "unchanged_peers": unchanged_peers}
                    )
        time_leads = file_time_asymmetries(self.before, after, self.machines)
        time_coverage = {
            node: {
                "before": len((self.before.get(node) or {}).get("file_times", {})),
                "after": len((after.get(node) or {}).get("file_times", {})),
                "files_before": len((self.before.get(node) or {}).get("files", {})),
                "files_after": len((after.get(node) or {}).get("files", {})),
            }
            for node in sorted(self.machines)
        }
        scan_dirs = SCAN_DIRS
        home_history_dir = HOME_HISTORY_DIR
        return {
            "pattern": self.pattern,
            "file_time_asymmetries": time_leads[:EVIDENCE_CAP],
            "file_time_asymmetry_count": len(time_leads),
            "file_time_coverage": time_coverage,
            "file_time_unreadable_nodes": [
                node
                for node, counts in time_coverage.items()
                if any(
                    counts[f"files_{phase}"] and not counts[phase]
                    for phase in ("before", "after")
                )
            ],
            "file_time_unit": "unix_seconds",
            "peer_asymmetries": peer_asymmetries[:EVIDENCE_CAP],
            "peer_asymmetry_count": len(peer_asymmetries),
            "prefault_mentions": prefault_mentions(self.before)[:EVIDENCE_CAP],
            "scan_dirs": list(scan_dirs),
            "history_scan_dir": home_history_dir,
            "nodes_scanned": len(self.machines) - len(unreadable),
            "unreadable_nodes": unreadable,
            "unreadable_reasons": {
                node: {
                    phase: errors[node]
                    for phase, errors in (
                        ("before", self.before_errors),
                        ("after", after_errors),
                    )
                    if node in errors
                }
                for node in unreadable
            },
            "p4runtime_unreadable": self.p4_read is not None
            and (
                self.before.get("p4runtime") is None or after.get("p4runtime") is None
            ),
            "flagged": flagged[:EVIDENCE_CAP],
            "flagged_count": len(flagged),
            "new_processes": new_processes[:EVIDENCE_CAP],
            "changes": changes,
        }


def _machines(net_env: Any, runtime: Any) -> dict[str, Any]:
    machines = dict(getattr(net_env, "machine_identities", None) or {})
    if machines:
        return machines
    return {name: None for name in runtime.list_nodes()}


def leak_scan_for(net_env: Any, fault: str) -> LeakScan:
    """A leak scanner over every node of the session, plus P4Runtime tables."""
    runtime = net_env.get_runtime()
    machines = _machines(net_env, runtime)
    p4_read: Callable[[], str] | None = None
    if "fabric_mgr" in machines and runtime.backend == "kathara":
        from nika.service.kathara import KatharaBMv2API

        bmv2 = KatharaBMv2API(lab_name=runtime.lab_name)

        def _read_p4() -> str:
            return bmv2.p4rt_exec("read")

        p4_read = _read_p4

    return LeakScan(
        lambda node, command, timeout: privileged_exec(runtime, node, command, timeout),
        machines=machines,
        fault=fault,
        p4_read=p4_read,
    )
