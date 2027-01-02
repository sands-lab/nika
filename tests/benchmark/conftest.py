"""Read-only published release inputs. Each test owns its client and trial files."""

from collections.abc import Callable
from copy import deepcopy
from functools import cache

import pytest

from nika.release.catalog import BenchmarkRelease, load_release


@pytest.fixture(scope="session")
def published_release() -> Callable[..., BenchmarkRelease]:
    """Cache unmodified catalog inputs. Tests patching the loader call it directly."""
    cached = cache(load_release)

    def load(version: str, split: str, *, read_tasks: bool = True) -> BenchmarkRelease:
        return deepcopy(cached(version, split=split, read_tasks=read_tasks))

    return load


@pytest.fixture
def published_dev_manifest(published_release) -> BenchmarkRelease:
    return published_release("0.2.0", "dev", read_tasks=False)
