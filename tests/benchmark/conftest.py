"""Read-only published release inputs. Each test owns its client and trial files."""

from collections.abc import Callable
from functools import cache

import pytest

from nika.release.catalog import BenchmarkRelease, load_release


@pytest.fixture(scope="session")
def published_test_split() -> Callable[[str], BenchmarkRelease]:
    @cache
    def load(version: str) -> BenchmarkRelease:
        return load_release(version, split="test")

    return load


@pytest.fixture(scope="session")
def published_dev_manifest() -> BenchmarkRelease:
    return load_release("0.2.0", split="dev", read_tasks=False)
