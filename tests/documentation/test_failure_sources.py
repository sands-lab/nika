"""The public source reference covers the registry and stays reproducible."""

import pytest

from nika.failures.registry import failure_classes
from scripts.failure_sources import (
    REFERENCE,
    load_catalog,
    render_markdown,
    validate_catalog,
)

pytestmark = pytest.mark.contract


def test_failure_sources_cover_the_registry_and_render_the_reference():
    catalog = load_catalog()
    registry = failure_classes()
    validate_catalog(catalog, registry)
    assert catalog.keys() == registry.keys()
    reference = REFERENCE.read_text()
    assert reference == render_markdown(catalog, registry, reference)
    row = next(line for line in reference.splitlines() if "| `link_down` |" in line)
    with pytest.raises(ValueError, match="Malformed failure row"):
        render_markdown(
            catalog, registry, reference.replace(row, row.rsplit("|", 2)[0] + "|")
        )


def test_corruption_reference_links_to_the_playbook_and_probe_selector():
    import re

    links = re.findall(
        r"\(([^()]+/switch_internal_corruption\.py)#L(\d+)\)", REFERENCE.read_text()
    )
    assert len(links) == 2
    for (path, number), function in zip(
        links, ("oracle_playbook", "tcp_probe_pairs"), strict=True
    ):
        lines = (REFERENCE.parent / path).read_text().splitlines()
        assert 1 <= int(number) <= len(lines)
        assert lines[int(number) - 1].strip().startswith(f"def {function}(")
