"""Shared inputs and prerequisites for scenario synthesis and verification."""

from copy import deepcopy

import pytest

from tests.support.prerequisites import docker_available


@pytest.fixture(scope="session")
def isp_catalog():
    """Read registered ISP defaults once. Copy a profile before changing it."""
    from nika.failures import ensure_routing_failure_check_resolver_registered
    from nika.net_env.isp.validation.experiments import isp_catalog_profiles

    ensure_routing_failure_check_resolver_registered()
    return isp_catalog_profiles()


@pytest.fixture
def isp_profile(isp_catalog, topology, igp, bgp_mode, vendor):
    default = next(
        p for p in isp_catalog.values() if p["scenario"] == f"isp_{topology}"
    )
    profile = deepcopy(default)
    profile["deployment"].update(igp=igp, bgp_mode=bgp_mode, device_profile=vendor)
    return profile


@pytest.fixture(scope="session")
def batfish_service(pytestconfig):
    """Share one pinned analyzer on an allocated port, preserving other services."""
    from uuid import uuid4

    import docker
    from docker.errors import ImageNotFound

    from nika.validation.batfish.service import BATFISH_IMAGE, _wait_for_service

    if not docker_available():
        if pytestconfig.getoption("require_docker"):
            pytest.fail("Docker became unavailable after test collection")
        pytest.skip("Docker not available")
    client = docker.from_env()
    container = None
    try:
        try:
            client.images.get(BATFISH_IMAGE)
        except ImageNotFound:
            pytest.skip("Build the pinned Batfish experiment image first")
        container = client.containers.create(
            BATFISH_IMAGE,
            name=f"nika-test-batfish-{uuid4().hex[:12]}",
            ports={"9996/tcp": ("127.0.0.1", None)},
            environment={"JAVA_TOOL_OPTIONS": "-Xmx8g"},
            mem_limit="10g",
            nano_cpus=2_000_000_000,
        )
        container.start()
        container.reload()
        port = int(
            container.attrs["NetworkSettings"]["Ports"]["9996/tcp"][0]["HostPort"]
        )
        _wait_for_service("127.0.0.1", port, 120)
        yield container.name, port
    finally:
        if container is not None:
            container.remove(force=True)
        client.close()


@pytest.fixture(scope="session")
def batfish_verifier(batfish_service):
    from nika.validation.batfish.verifier import BatfishVerifier

    _, port = batfish_service
    return BatfishVerifier(host="127.0.0.1", port=port)


@pytest.fixture
def netcomplete_image(docker_daemon):
    import docker
    from docker.errors import ImageNotFound

    client = docker.from_env()
    try:
        client.images.get("nika/netcomplete:experiment")
    except ImageNotFound:
        pytest.skip("Build the pinned NetComplete experiment image first")
    finally:
        client.close()
    return "nika/netcomplete:experiment"


@pytest.fixture
def katch_image(docker_daemon):
    import docker
    from docker.errors import ImageNotFound

    from nika.validation.netkat.verifier import KATCH_IMAGE

    client = docker.from_env()
    try:
        client.images.get(KATCH_IMAGE)
    except ImageNotFound:
        pytest.skip("Install the pinned KATch experiment image first")
    finally:
        client.close()
    return KATCH_IMAGE
