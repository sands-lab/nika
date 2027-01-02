"""Render failure coverage from the current registry and a release's task files."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from itertools import chain, groupby
from pathlib import Path

from nika.config import BENCHMARK_DIR, BENCHMARK_VERSION, REPO_ROOT
from nika.failures.base import FailureDomain
from nika.failures.registry import compatible, failure_classes, get_failure_class
from nika.incident import is_healthy_case, row_failures
from nika.net_env.net_env_pool import (
    coverage_columns,
    list_all_net_envs,
    parse_column,
    scenario_device_profiles,
    scenario_environment,
    scenario_selects_protocols,
)
from nika.net_env.routing.igp.config import DEFAULT_IGP
from nika.release.load_config import (
    frozen_catalog_row,
    read_benchmark_document,
)
from nika.workflows.benchmark.profile_validation import (
    FAILED,
    UNSUPPORTED,
    VALIDATED,
    cell_key,
    load_results,
)

DOCS_PATH = REPO_ROOT / "specs" / "generated" / "coverage-matrix.md"
DEFAULT_RELEASE = BENCHMARK_DIR / "releases" / BENCHMARK_VERSION

DOMAIN_LABEL: dict[FailureDomain, str] = {
    FailureDomain.LINK_INTERFACE: "Link & Interface",
    FailureDomain.ROUTING_CONTROL_PLANE: "Routing & Control Plane",
    FailureDomain.FORWARDING_ENCAPSULATION_POLICY: "Forwarding, Encapsulation & Policy",
    FailureDomain.SERVICE_NETWORKING: "Service Networking",
    FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE: "Management & Orchestration Plane",
    FailureDomain.ADDRESSING_NEIGHBOR_NAMING: "Addressing, Neighbor & Naming",
    FailureDomain.ENDPOINT_APPLICATION: "Endpoint & Application",
    FailureDomain.TRAFFIC_QUEUEING_RESOURCE: "Traffic, Queueing & Resource",
    FailureDomain.SECURITY: "Security",
}

SCENARIO_DISPLAY: dict[str, str] = {
    "campus_lan": "campus",
    "dc_clos": "clos",
    "enterprise_branch": "enterprise",
    "k8s_lab": "k8s",
    "llmd_lab": "llmd",
}

MARK_COMPATIBLE = "○"
MARK_RELEASE = "●"
MARK_NATIVE = "◆"
VALIDATION_MARKS = {VALIDATED: "✓", FAILED: "✗", UNSUPPORTED: "–"}
# The ISP column samples one topology. Individual failures can restrict topologies.
ISP_REPRESENTATIVE = "isp_abilene"


def release_pairs(release_dir: Path) -> set[tuple[str, str]]:
    """Read the split files without resolving historical IDs against current code."""
    pairs = set()
    for filename in ("dev.yaml", "test.yaml"):
        path = release_dir / filename
        for task in read_benchmark_document(path)["cases"]:
            row = frozen_catalog_row(task)
            column = row["scenario"]
            if scenario_selects_protocols(column):
                bgp = row.get("bgp_mode")
                variant = (
                    bgp if bgp and bgp != "none" else row.get("igp") or DEFAULT_IGP
                )
                column = f"{column}/{variant}"
            pairs.update(
                (column, failure)
                for failure in row_failures(row)
                if not is_healthy_case(failure)
            )
    return pairs


def _table(
    columns: list[tuple[str, str | None]],
    rows: Iterable[tuple[str, list[str]]],
) -> str:
    """Group protocol or platform variants under their scenario heading."""
    headers = ['<th rowspan="2">Failure</th>']
    variants = []
    for scenario, group in groupby(columns, key=lambda column: column[0]):
        display = SCENARIO_DISPLAY.get(scenario, scenario)
        labels = [label for _, label in group if label is not None]
        span = f'colspan="{len(labels)}"' if labels else 'rowspan="2"'
        headers.append(f"<th {span}>{display}</th>")
        variants.extend(f"<th>{label}</th>" for label in labels)
    lines = [
        "<table>",
        "<thead>",
        "<tr>" + "".join(headers) + "</tr>",
        "<tr>" + "".join(variants) + "</tr>",
        "</thead>",
        "<tbody>",
    ]
    for failure, cells in rows:
        data = "".join(f'<td align="center">{value}</td>' for value in cells)
        lines.append(f"<tr><td><code>{failure}</code></td>{data}</tr>")
    lines.extend(["</tbody>", "</table>"])
    return "\n".join(lines)


def _profile_environments() -> list[tuple[str, str]]:
    """(environment key, scenario that stands for it) with native profiles."""
    environments = [
        (name, name)
        for name, spec in sorted(list_all_net_envs().items())
        if spec.device_profiles
        and not spec.benchmark_excluded
        and not scenario_selects_protocols(name)
    ]
    return environments + [
        (scenario_environment(ISP_REPRESENTATIVE), ISP_REPRESENTATIVE)
    ]


def _profile_cell(
    failure: str, scenario: str, environment: str, profile: str, results: dict
) -> str:
    cls = get_failure_class(failure)
    if cls is None or not cls.is_compatible(scenario, profile):
        return ""
    mark = MARK_NATIVE if cls.runs_on_device_profile(profile) else MARK_COMPATIBLE
    record = results.get(cell_key(environment, profile, failure))
    if record is not None:
        mark += VALIDATION_MARKS.get(record["status"], "?")
    return mark


def render_coverage(release_dir: Path) -> str:
    pairs = release_pairs(release_dir)
    columns = coverage_columns()
    headers = [parse_column(column) for column in columns]
    registry = failure_classes()
    by_domain = {domain: [] for domain in FailureDomain}
    for name, cls in sorted(registry.items()):
        if cls.META is None:
            continue
        by_domain[cls.META.failure_domain].append(name)
    sections = [
        "# Failure coverage by environment",
        "<!-- Generated by scripts/render_coverage_matrix.py --write-docs. -->",
        f"A blank cell means incompatible. `{MARK_COMPATIBLE}` marks a compatible pair. "
        f"`{MARK_RELEASE}` also requires that exact failure ID and configuration in Dev or Test of `{release_dir.name}`. "
        "Candidate generation checks individual targets separately. Only environments with coverage columns appear here.",
    ]
    retired = sorted({failure for _, failure in pairs} - registry.keys())
    if retired:
        sections.append(
            f"Release `{release_dir.name}` also uses "
            + ", ".join(f"`{name}`" for name in retired)
            + ", which the current registry omits."
        )
    for domain, names in by_domain.items():
        if not names:
            continue
        rows = []
        for name in names:
            cells = []
            for column in columns:
                if not compatible(name, column):
                    cells.append("")
                elif (column, name) in pairs:
                    cells.append(MARK_RELEASE)
                else:
                    cells.append(MARK_COMPATIBLE)
            rows.append((name, cells))
        sections.extend([f"## {DOMAIN_LABEL[domain]}", _table(headers, rows)])

    profiles = [
        (environment, scenario, profile)
        for environment, scenario in _profile_environments()
        for profile in scenario_device_profiles(scenario)
    ]
    results = load_results()
    sections.extend(
        [
            "## Native router profiles",
            f"`{MARK_NATIVE}` includes native routers. `{MARK_COMPATIBLE}` applies only to FRR or Linux nodes. "
            f"`{scenario_environment(ISP_REPRESENTATIVE)}` uses `{ISP_REPRESENTATIVE}` for capability checks. Validation samples one topology per profile and failure. "
            f"The last [profile check](../../benchmark/working/validation/device_profiles.yaml) adds "
            f"`{VALIDATION_MARKS[VALIDATED]}` for validated, `{VALIDATION_MARKS[FAILED]}` for failed or "
            f"`{VALIDATION_MARKS[UNSUPPORTED]}` for unsupported. No suffix means no recorded check.",
        ]
    )
    rows = []
    for name in chain.from_iterable(by_domain.values()):
        cells = [
            _profile_cell(name, scenario, env, profile, results)
            for env, scenario, profile in profiles
        ]
        if any(cells):
            rows.append((name, cells))
    sections.append(_table([(env, profile) for env, _, profile in profiles], rows))
    return "\n\n".join(sections) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release-dir",
        type=Path,
        default=DEFAULT_RELEASE,
        help="Release directory with dev.yaml and test.yaml",
    )
    parser.add_argument(
        "--write-docs",
        action="store_true",
        help=f"Write the generated reference to {DOCS_PATH}",
    )
    args = parser.parse_args()
    reference = render_coverage(args.release_dir)
    if args.write_docs:
        DOCS_PATH.parent.mkdir(parents=True, exist_ok=True)
        DOCS_PATH.write_text(reference, encoding="utf-8")
        print(f"Updated {DOCS_PATH}")
        return
    print(reference, end="")


if __name__ == "__main__":
    main()
