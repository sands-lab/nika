"""Validate public fault evidence and report coverage against the live registry."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "specs/failure-sources.json"
REFERENCE = ROOT / "specs/failure-reference.md"
SOURCE_TYPES = (
    "incident_report",
    "operator_mailing_list",
    "vendor_documentation",
    "rfc",
    "paper",
)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_type: Literal[
        "incident_report",
        "operator_mailing_list",
        "vendor_documentation",
        "rfc",
        "paper",
    ]
    title: str = Field(min_length=1)
    url: HttpUrl
    locator: str = Field(min_length=1)
    excerpt: str = Field(min_length=1)
    supports: Literal["mechanism", "reference_implementation", "symptom"]
    correspondence: str = Field(min_length=1)
    limitation: str = Field(min_length=1)
    accessed: date


class FaultEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    implementation: str
    symbol: str
    sources: list[Evidence] = Field(min_length=1)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def load_catalog(path: Path = CATALOG) -> dict[str, FaultEvidence]:
    raw = json.loads(path.read_text(), object_pairs_hook=unique_object)
    return {name: FaultEvidence.model_validate(record) for name, record in raw.items()}


def validate_catalog(catalog, registry):
    unknown = catalog.keys() - registry.keys()
    if unknown:
        raise ValueError(f"Unregistered failure IDs: {sorted(unknown)}")
    for name, record in catalog.items():
        cls = registry[name]
        expected_path = Path(__import__(cls.__module__, fromlist=["__file__"]).__file__)
        if (ROOT / record.implementation).resolve() != expected_path.resolve():
            raise ValueError(f"Implementation path differs from registry: {name}")
        if record.symbol != cls.__name__:
            raise ValueError(f"Implementation symbol differs from registry: {name}")
        urls = [str(source.url) for source in record.sources]
        if len(set(urls)) != len(urls):
            raise ValueError(f"Duplicate source URL for {name}")


def report(catalog, registry):
    counts = Counter(
        source.source_type for item in catalog.values() for source in item.sources
    )
    fault_counts = Counter(
        kind
        for item in catalog.values()
        for kind in {s.source_type for s in item.sources}
    )
    return {
        "registered_faults": len(registry),
        "reviewed_faults": len(catalog),
        "pending_faults": sorted(registry.keys() - catalog.keys()),
        "source_records_by_type": {kind: counts[kind] for kind in SOURCE_TYPES},
        "faults_by_source_type": {kind: fault_counts[kind] for kind in SOURCE_TYPES},
        "faults": {
            name: item.model_dump(mode="json") for name, item in sorted(catalog.items())
        },
    }


def render_csv(catalog, registry):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Failure ID", "Domain", "Sources", "Source types"])
    for name, cls in sorted(registry.items()):
        sources = catalog[name].sources if name in catalog else []
        writer.writerow(
            [
                name,
                str(cls.failure_domain),
                " ; ".join(str(s.url) for s in sources),
                " ; ".join(sorted({s.source_type for s in sources})),
            ]
        )
    return output.getvalue()


def render_markdown(catalog, registry, reference):
    """Refresh only the final Sources column of each registered failure."""
    seen = set()
    lines = []
    separators = 0
    for line in reference.splitlines():
        if line.startswith("| Root cause | Failure ID |"):
            if not line.endswith(" Sources |"):
                raise ValueError("Failure tables must end with the Sources column")
            separators = line.count("|")
        elif not line.startswith("|"):
            separators = 0
        elif separators and not line.startswith("| ---"):
            if not line.endswith("|") or line.count("|") != separators:
                raise ValueError(f"Malformed failure row: {line[:100]}")
            match = re.match(r"^\| [^|]+\| `([^`]+)` \|", line)
            if not match or match[1] not in registry or match[1] in seen:
                raise ValueError(f"Invalid or duplicate failure row: {line[:100]}")
            name = match[1]
            seen.add(name)
            sources = catalog[name].sources if name in catalog else []
            links = " · ".join(f"[{s.title}](<{s.url}>)" for s in sources)
            line = f"{line.rsplit('|', 2)[0]}| {links or 'Pending'} |"
        lines.append(line)
    if missing := registry.keys() - seen:
        raise ValueError(f"Missing failure rows: {sorted(missing)}")
    return "\n".join(lines) + "\n"


def main():
    from nika.failures.registry import failure_classes

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument("--format", choices=("json", "csv", "markdown"), default="json")
    parser.add_argument(
        "--write-docs",
        action="store_true",
        help="Update source links in specs/failure-reference.md.",
    )
    args = parser.parse_args()
    catalog = load_catalog()
    registry = failure_classes()
    validate_catalog(catalog, registry)
    if args.write_docs or args.format == "markdown":
        rendered = render_markdown(catalog, registry, REFERENCE.read_text())
        if args.write_docs:
            REFERENCE.write_text(rendered)
        else:
            print(rendered, end="")
    elif args.format == "csv":
        print(render_csv(catalog, registry), end="")
    else:
        print(json.dumps(report(catalog, registry), indent=2))
    return int(args.require_complete and catalog.keys() != registry.keys())


if __name__ == "__main__":
    raise SystemExit(main())
