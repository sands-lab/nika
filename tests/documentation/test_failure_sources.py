"""The failure catalog covers the registry and its generated pages stay in sync."""

import re

import pytest

from nika.failures.registry import failure_classes
from scripts.failure_sources import (
    CATALOG,
    GENERATED,
    REGENERATE,
    ROOT,
    load_catalog,
    load_raw,
    render_outputs,
    validate_catalog,
)

pytestmark = pytest.mark.contract


def test_failure_catalog_covers_the_registry_and_matches_generated_pages():
    registry = failure_classes()
    catalog = load_catalog()
    validate_catalog(catalog, registry)
    missing = sorted(registry.keys() - catalog.failures.keys())
    assert not missing, (
        f"Failures without an entry in specs/failure-sources.json: {missing}. "
        "Add the reference fields and at least one public source for each, "
        f"then run `{REGENERATE}`."
    )
    outputs = render_outputs(load_raw(), registry)
    stale = sorted(
        str(path.relative_to(ROOT))
        for path, text in outputs.items()
        if not path.exists() or path.read_text() != text
    )
    assert not stale, (
        f"Out of date: {stale}. Edit specs/failure-sources.json, never the "
        f"generated pages, then run `{REGENERATE}` and commit the result."
    )
    extra = sorted(
        str(path.relative_to(ROOT))
        for path in set(GENERATED.glob("*.md")) - outputs.keys()
    )
    assert not extra, (
        f"Unrendered files in specs/generated/failures/: {extra}. Run `{REGENERATE}`."
    )


def test_render_rejects_a_failure_without_reference_fields():
    raw = load_raw()
    del raw["failures"]["link_down"]["injection_method"]
    with pytest.raises(ValueError, match="injection_method"):
        render_outputs(raw, failure_classes())
    raw = load_raw()
    del raw["failures"]["link_down"]
    with pytest.raises(ValueError, match="link_down"):
        render_outputs(raw, failure_classes())


def test_corruption_page_links_to_the_playbook_and_probe_selector():
    page = GENERATED / "forwarding_encapsulation_policy.md"
    links = re.findall(
        r"\(([^()]+/switch_internal_corruption\.py)#L(\d+)\)", page.read_text()
    )
    assert len(links) == 2
    for (path, number), function in zip(
        links, ("oracle_playbook", "tcp_probe_pairs"), strict=True
    ):
        lines = (page.parent / path).read_text().splitlines()
        assert 1 <= int(number) <= len(lines)
        assert lines[int(number) - 1].strip().startswith(f"def {function}("), (
            f"Update the #L{number} link in {CATALOG.name} to the line of {function}()"
        )
