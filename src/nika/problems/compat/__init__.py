"""Failures kept only to run older benchmark releases; never registered."""

RELEASE_010 = "0.1.0"
LEGACY_REVISIONS = frozenset({"0.1", "0.2"})
PUBLISHED_RELEASES = frozenset({RELEASE_010, "0.2.0", "0.2.1"})


def _revision_of(release: str) -> str:
    parts = release.strip().split(".")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{parts[0]}.{parts[1]}"
    return release.strip()


def is_published_legacy_release(release: str | None) -> bool:
    """Return whether *release* is a published release that keeps its legacy contract."""
    if release is None:
        return False
    return release in PUBLISHED_RELEASES or _revision_of(release) in LEGACY_REVISIONS


def is_task_release(release: str | None) -> bool:
    """Return whether *release* is a frozen release on the current task contract.

    Every release after the published legacy ones (0.3.0, 0.3.1, ...) is one.
    Working-catalog runs have no release and are not.
    """
    return release is not None and not is_published_legacy_release(release)
