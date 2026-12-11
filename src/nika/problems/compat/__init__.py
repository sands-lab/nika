"""Failures kept only to run older benchmark releases; never registered."""

RELEASE_010 = "0.1.0"
PUBLISHED_RELEASES = frozenset({RELEASE_010, "0.2.0"})


def is_published_legacy_release(release: str | None) -> bool:
    """Return whether *release* is a published release that keeps its legacy contract."""
    return release in PUBLISHED_RELEASES


def is_task_release(release: str | None) -> bool:
    """Return whether *release* is a frozen release on the current task contract.

    Every release after the published legacy ones (0.3.0, 0.3.1, ...) is one.
    Working-catalog runs have no release and are not.
    """
    return release is not None and not is_published_legacy_release(release)
