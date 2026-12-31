"""Linux TCP counters shared by symptom probes."""


def tcp_ext_counters(netstat: str, *names: str) -> dict[str, int]:
    """Read selected TCP extension counters from the kernel's paired netstat rows."""
    lines = netstat.splitlines()
    for header, values in zip(lines, lines[1:], strict=False):
        keys, counts = header.split(), values.split()
        if keys[:1] == ["TcpExt:"] and counts[:1] == ["TcpExt:"]:
            fields = dict(zip(keys[1:], counts[1:], strict=False))
            return {
                key: int(fields[key]) for key in names if fields.get(key, "").isdigit()
            }
    return {}
