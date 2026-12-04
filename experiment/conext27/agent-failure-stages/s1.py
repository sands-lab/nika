"""Match named diagnosis tool targets to release resources."""

import re
import shlex

TARGET_FIELDS = {
    "host", "host_name", "device", "device_name", "node", "node_name",
    "client_host_name", "server_host_name", "source", "destination", "sources",
    "targets", "target", "source_host", "destination_host",
}
TARGET_TOOLS = {
    "active_tcp_probe", "curl_web_test", "exec_shell", "execute_cli",
    "frr_get_rpki_status", "iperf_test", "p4rt_exec", "packet_capture_start",
    "run_pingmesh_snapshot", "run_srl_cli", "sr_cli_execute", "srl_cli",
    "srl_cli_execute", "srl_exec_cli", "srlinux_exec_cli",
}
KUBE_KIND = {
    "svc": "service", "services": "service", "networkpolicies": "networkpolicy",
    "netpol": "networkpolicy",
}


def name_token(text, name):
    return bool(re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", text))


def values(raw):
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list):
        return {item for item in raw if isinstance(item, str)}
    return set()


def tokens(command):
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def k8s_target(command, resource, args):
    kind = resource["k8s_kind"].lower()
    name = resource["name"]
    namespace = resource.get("namespace") or "default"
    for part in re.split(r"[;|&\n]+", command):
        words = tokens(part)
        if "kubectl" not in words:
            continue
        verb = next((v for v in ("get", "describe", "logs") if v in words), None)
        if verb is None:
            continue
        ns = "default"
        for i, word in enumerate(words[:-1]):
            if word in ("-n", "--namespace"):
                ns = words[i + 1]
        for word in words:
            if word.startswith("--namespace="):
                ns = word.partition("=")[2]
        if ns != namespace and not ({"-A", "--all-namespaces"} & set(words)):
            continue
        tail = words[words.index(verb) + 1:]
        for raw in tail:
            object_kind, sep, object_name = raw.lower().partition("/")
            if KUBE_KIND.get(object_kind, object_kind) != kind:
                continue
            if (sep and object_name == name) or (not sep and name in tail):
                return True
    structured_kind = str(args.get("kind", args.get("resource_type", ""))).lower()
    return (
        KUBE_KIND.get(structured_kind, structured_kind) == kind
        and args.get("name", args.get("resource_name")) == name
        and args.get("namespace", "default") == namespace
    )


def covers_interface(command, interface):
    for part in re.split(r"[;|&\n]+", command):
        words = tokens(part)
        if name_token(part, interface):
            return True
        if not words:
            continue
        # Inventory probes address all interfaces when no device is selected.
        if words[0] == "ip":
            args = [word for word in words[1:] if not word.startswith("-")]
            if args and args[0] in {"a", "addr", "address", "l", "link"}:
                if not ({"dev", "device"} & set(args)) and args[-1] in {
                    "a", "addr", "address", "l", "link", "show", "list",
                }:
                    return True
    return False


def targets_resource(call, resource):
    tool = call.tool.split("__")[-1]
    args = call.args
    command = args.get("command")
    command = command if isinstance(command, str) else ""
    kind = resource["kind"]
    if kind == "k8s":
        return (tool == "exec_shell" or tool.startswith("k8s_")) and k8s_target(
            command, resource, args
        )
    if tool not in TARGET_TOOLS:
        return False
    targets = set().union(*(values(args.get(field)) for field in TARGET_FIELDS))
    if tool == "p4rt_exec" and isinstance(args.get("args"), str):
        argv = tokens(args["args"])
        for i, word in enumerate(argv):
            if word == "--switch" and i + 1 < len(argv):
                targets.add(argv[i + 1])
            elif word.startswith("--switch="):
                targets.add(word.partition("=")[2])
    scoped_hosts = targets.copy()
    if tool == "exec_shell":
        # Match direct network probe destinations, not descriptive command text.
        for part in re.split(r"[;|&\n]+", command):
            words = tokens(part)
            if words and words[0] in {"ping", "ping6", "dig", "nslookup", "curl", "traceroute"}:
                targets.update(words[1:])
    if kind == "node":
        return resource["node"] in targets
    if kind == "interface":
        return (
            f"{resource['node']}:{resource['name']}" in targets
            or resource["node"] in scoped_hosts
            and (
                args.get("interface") == resource["name"]
                or covers_interface(command, resource["name"])
            )
        )
    if kind == "link":
        return any(
            endpoint in targets or endpoint.split(":", 1)[0] in targets
            for endpoint in resource["name"].split("--")
        )
    raise ValueError(f"Unknown resource kind {kind!r}")


def hit_rows(calls, resource):
    return [call.row for call in calls if targets_resource(call, resource)]
