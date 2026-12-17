"""IOS XR IS-IS adjacency observations."""

import re

ISIS_ADJACENCY_COMMAND = "/pkg/bin/xr_cli 'show isis adjacency'"
_XR_INTERFACE_ABBREVIATIONS = {"Gi": "GigabitEthernet"}


def parse_iosxr_isis_adjacencies(output: str) -> set[tuple[str, str]]:
    """Return ``(system id, interface)`` pairs of Up Level-2 adjacencies.

    A Level-2 table with no rows means no neighbors. Output without the table
    is a CLI or parser error and must not be read as a down adjacency.
    """
    if not re.search(r"IS-IS \S+ Level-2 adjacencies:", output):
        if re.search(r"Total adjacency count:\s*0|No IS-IS", output):
            return set()
        raise ValueError("IOS XR returned no recognizable IS-IS adjacency table")
    adjacencies = set()
    for line in output.split("Level-2 adjacencies:", 1)[1].splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[0] in {"System", "BFD", "Total"}:
            continue
        match = re.fullmatch(r"([A-Za-z]+)(\d+(?:/\d+)*)", fields[1])
        if match is None:
            raise ValueError(f"Malformed IOS XR IS-IS adjacency row: {line.strip()}")
        prefix = _XR_INTERFACE_ABBREVIATIONS.get(match[1], match[1])
        if fields[3] == "Up":
            adjacencies.add((fields[0], f"{prefix}{match[2]}"))
    return adjacencies
