"""Failures kept only to run older benchmark releases; never registered."""

RELEASE_010 = "0.1.0"
# Published releases whose tasks the installed NIKA can still deploy with their
# legacy failures. Release 0.1.0 runs only on its pinned benchmark engine.
PUBLISHED_RELEASES = frozenset({"0.2.0"})
# Releases that predate the current task contract.
LEGACY_RELEASES = frozenset({RELEASE_010, "0.2.0"})


def is_published_legacy_release(release: str | None) -> bool:
    """Return whether *release* is a published release that keeps its legacy contract."""
    return release in LEGACY_RELEASES


def is_task_release(release: str | None) -> bool:
    """Return whether *release* is a frozen release on the current task contract.

    Every release after the published legacy ones (0.3.0, 0.3.1, ...) is one.
    Working-catalog runs have no release and are not.
    """
    return release is not None and not is_published_legacy_release(release)
