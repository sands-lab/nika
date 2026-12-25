from __future__ import annotations

import fcntl
from pathlib import Path
from uuid import uuid4

import pytest

from tests.support.integration_pipeline import load_test_env
from tests.support.official_release import install as install_official_releases
from tests.support.prerequisites import (
    commands_available,
    docker_available,
    linux_vrf_available,
    privileged_lab_supported,
)
from tests.support.scenarios import register_test_scenarios

load_test_env()
register_test_scenarios()

_SANDBOX_E2E_LOCK = Path("/tmp/nika-sandbox-e2e.lock")


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "spec(rule_id): the test checks the spec rule with this ID, such as "
        "B-PRESENCE-2 (additional marker)",
    )


def pytest_addoption(parser):
    parser.addoption(
        "--require-docker",
        action="store_true",
        help="Fail a lab job if the Docker daemon is unavailable.",
    )


def pytest_collection_finish(session):
    if session.config.getoption("require_docker") and not docker_available():
        raise pytest.UsageError(
            "The selected lab job requires a reachable Docker daemon"
        )


@pytest.fixture(scope="module")
def docker_daemon(pytestconfig):
    if not docker_available():
        if pytestconfig.getoption("require_docker"):
            pytest.fail("Docker became unavailable after test collection")
        pytest.skip("Docker required")


@pytest.fixture(scope="module")
def require_containerlab(docker_daemon):
    if not commands_available("clab", "gnmic"):
        pytest.skip("Containerlab and gnmic required")


@pytest.fixture(scope="module")
def require_privileged_lab(docker_daemon):
    if not privileged_lab_supported():
        pytest.skip("Privileged Kathara/k3s lab support required")


@pytest.fixture(scope="module")
def require_linux_vrf():
    if not linux_vrf_available():
        pytest.skip("Host kernel lacks Linux VRF")


@pytest.fixture(scope="session")
def bundled_candidates() -> list[dict]:
    """Read the working pool once for tests that only inspect its rows."""
    from nika.config import BENCHMARK_DIR
    from nika.release.load_config import load_benchmark_input

    return load_benchmark_input(BENCHMARK_DIR / "working" / "pool")


@pytest.fixture(scope="session")
def working_cases() -> list[dict]:
    """Read the working benchmark cases once for tests that only inspect them."""
    from nika.config import BENCHMARK_DIR
    from nika.release.load_config import load_benchmark_yaml

    return load_benchmark_yaml(BENCHMARK_DIR / "working" / "cases.yaml")


def _is_sandbox_e2e_test(node_path: str) -> bool:
    return (
        "test_sandbox_agents.py" in node_path
        or "test_sandbox_benchmark.py" in node_path
    )


@pytest.fixture(autouse=True)
def isolate_run_config():
    """Clear process-global RunConfig cache before and after every test."""
    from nika.run_config.loader import reset_run_config

    reset_run_config()
    yield
    reset_run_config()


@pytest.fixture(autouse=True)
def isolate_host_state(request: pytest.FixtureRequest, monkeypatch, tmp_path_factory):
    """Create progress and offline session state lazily, outside the shared runtime."""
    root = tmp_path_factory.getbasetemp() / uuid4().hex
    monkeypatch.setattr(
        "nika.metrics.run_progress.benchmark_runs_dir",
        lambda: root / "benchmark_runs",
    )
    if any(request.node.get_closest_marker(tier) for tier in ("integration", "e2e")):
        return

    monkeypatch.setenv("NIKA_STATE_DIR", str(root))
    monkeypatch.setattr("nika.metrics.stack.is_observability_on", lambda: False)


@pytest.fixture(autouse=True)
def official_releases(request: pytest.FixtureRequest, monkeypatch):
    """Serve official release tags from local files instead of GitHub.

    ``live`` tests read the real tags.
    """
    if request.node.get_closest_marker("live"):
        return None
    return install_official_releases(monkeypatch)


@pytest.fixture(autouse=True)
def sandbox_e2e_serial(request: pytest.FixtureRequest):
    """Serialize sandbox E2E tests that share sbx / MCP gateway resources."""
    node_path = str(request.node.fspath)
    if not _is_sandbox_e2e_test(node_path):
        yield
        return

    _SANDBOX_E2E_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with _SANDBOX_E2E_LOCK.open("w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _docker_unreachable_error(exc: BaseException) -> bool:
    """True when ``exc`` means the Docker daemon could not be contacted."""
    try:
        from docker.errors import DockerException
        from Kathara.exceptions import DockerDaemonConnectionError
    except ImportError:
        return False
    return isinstance(exc, (DockerDaemonConnectionError, DockerException))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    return (yield from _skip_when_docker_unreachable(item))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    return (yield from _skip_when_docker_unreachable(item))


def _skip_when_docker_unreachable(item):
    """Only local lab tests may skip an unreachable Docker daemon."""
    if item.config.getoption("require_docker") or not (
        "integration" in item.keywords or "e2e" in item.keywords
    ):
        return (yield)
    try:
        return (yield)
    except Exception as exc:
        if _docker_unreachable_error(exc) and not docker_available():
            pytest.skip(f"Docker daemon unavailable: {type(exc).__name__}")
        raise


def pytest_collection_modifyitems(config, items):
    """Require one explicit execution tier per collected test."""
    tiers = {"unit", "contract", "integration", "e2e"}
    invalid = []
    for item in items:
        marked = tiers.intersection(mark.name for mark in item.iter_markers())
        if len(marked) != 1:
            invalid.append(f"{item.nodeid}: {', '.join(sorted(marked)) or 'unmarked'}")
    if invalid:
        raise pytest.UsageError(
            "Tests need exactly one execution tier (unit, contract, integration, e2e):\n"
            + "\n".join(invalid)
            + "\nFix: set one tier, for example pytestmark = pytest.mark.unit at module "
            "level or @pytest.mark.contract on the test. Do not combine tiers."
            "\nRule: specs/testing.md#collection-and-ownership."
        )
