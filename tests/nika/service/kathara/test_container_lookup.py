"""Resolve Kathara containers without inspecting their image tags."""

from unittest.mock import Mock

from docker.errors import NotFound
import pytest
from Kathara.exceptions import MachineNotFoundError
from Kathara.manager.docker.stats.DockerMachineStats import DockerMachineStats

from nika.service.kathara import docker_utils

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "mismatch", [None, "app", "lab_hash", "name", "user", "renamed"]
)
def test_named_container_must_match_the_lab_and_user(monkeypatch, mismatch):
    kathara = Mock()
    manager = Mock(spec=docker_utils.DockerManager)
    kathara.manager = manager
    manager.docker_machine.get_container_name.return_value = "kathara_user_router_lab"
    monkeypatch.setattr(docker_utils.Kathara, "get_instance", lambda: kathara)
    labels = {
        "app": "kathara",
        "lab_hash": docker_utils.utils.generate_urlsafe_hash("lab"),
        "name": "router",
        "user": docker_utils.utils.get_current_user_name(),
    }
    found = Mock(labels=labels)
    manager.client.containers.get.return_value = found
    if mismatch == "renamed":
        manager.client.containers.get.side_effect = NotFound("renamed")
    elif mismatch:
        labels[mismatch] = "unrelated"

    result = docker_utils.get_machine_container(lab_name="lab", host_name="router")
    if mismatch:
        assert result is kathara.get_machine_api_object.return_value
    else:
        assert result is found
        kathara.get_machine_api_object.assert_not_called()


def test_lookup_accepts_a_container_with_an_untagged_image(monkeypatch):
    container = Mock()
    container.labels = {"lab_hash": "lab", "name": "router", "user": "test"}
    container.name = "router"
    container.image.tags = []
    manager = Mock()
    manager.get_machine_stats.side_effect = lambda **kwargs: iter(
        [DockerMachineStats(container)]
    )
    manager.get_machine_api_object.return_value = container
    monkeypatch.setattr(docker_utils.Kathara, "get_instance", lambda: manager)

    assert (
        docker_utils.get_machine_container(lab_name="lab", host_name="router")
        is container
    )
    manager.get_machine_api_object.assert_called_once_with(
        machine_name="router", lab_name="lab"
    )


def test_missing_container_raises_value_error(monkeypatch):
    manager = Mock()
    manager.get_machine_api_object.side_effect = MachineNotFoundError("missing")
    monkeypatch.setattr(docker_utils.Kathara, "get_instance", lambda: manager)

    with pytest.raises(ValueError, match="No container found"):
        docker_utils.get_machine_container(lab_name="lab", host_name="router")
