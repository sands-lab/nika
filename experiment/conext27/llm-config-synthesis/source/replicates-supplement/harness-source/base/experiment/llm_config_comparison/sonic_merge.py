"""Publish complete SONiC attempts alongside existing RQ1 v2 receipts."""

import argparse
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .metrics import live_pass
from .run import write_json
from .v2 import MAX_REPAIRS, SONIC_SOURCE, passing_baseline, read_json
from .v2_summary import collect, export


def merge(root):
    full, supplement = root / "full", root / "sonic-supplement"
    existing = read_json(full / "inventory.json")
    added = read_json(supplement / "inventory.json")
    if set(added) != {"isp-sonic", "isp-isis-sonic"} or any(
        row.get("nika_commit") != SONIC_SOURCE or row.get("platform") != "sonic"
        for row in added.values()
    ):
        raise ValueError("The supplement requires both pinned SONiC variants")
    if len(existing.keys() - added.keys()) != 26 or any(
        existing[key] != added[key] for key in existing.keys() & added.keys()
    ):
        raise ValueError("The merged inventory requires the original 26 variants")
    for pair in collect(supplement):
        rounds = pair["rounds"]
        if not rounds or rounds[-1]["status"] != "evaluated":
            raise ValueError(
                f"Incomplete SONiC pair {pair['variant']}/{pair['system']}"
            )
        final = rounds[-1]
        if pair["system"] == "netdojo":
            ready = len(rounds) == 1 and passing_baseline(final, "sonic")
        else:
            ready = live_pass(final) or final["round"] == MAX_REPAIRS
        if not ready:
            raise ValueError(
                f"Unfinished SONiC pair {pair['variant']}/{pair['system']}"
            )
    for variant in added:
        source, target = supplement / variant, full / variant
        if target.exists():
            left = {
                path.relative_to(source): path
                for path in source.rglob("*")
                if path.is_file()
            }
            right = {
                path.relative_to(target): path
                for path in target.rglob("*")
                if path.is_file()
            }
            if left.keys() != right.keys() or any(
                path.read_bytes() != right[name].read_bytes()
                for name, path in left.items()
            ):
                raise FileExistsError(target)
        else:
            with TemporaryDirectory(prefix=f".{variant}-", dir=full) as pending:
                staged = Path(pending) / variant
                shutil.copytree(source, staged)
                staged.replace(target)
    write_json(full / "inventory.json", existing | added)
    export(full)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    merge(parser.parse_args().root)


if __name__ == "__main__":
    main()
