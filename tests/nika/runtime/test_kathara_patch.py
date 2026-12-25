"""Tests for Kathara runtime patches."""

from __future__ import annotations

import pytest

import nika.runtime.kathara.patch as kathara_patch

pytestmark = pytest.mark.unit


class KatharaPrivilegedPatchTest:
    def test_patch_marks_docker_machine_create(self) -> None:
        from Kathara.manager.docker.DockerMachine import DockerMachine

        kathara_patch.patch_kathara_privileged_without_root()
        assert getattr(DockerMachine.create, "_nika_priv_without_root", False)

    def test_allow_when_docker_reachable_and_not_root(self, monkeypatch) -> None:
        monkeypatch.setattr(kathara_patch, "docker_engine_reachable", lambda: True)

        assert kathara_patch.allow_privileged_without_root(is_admin=False) is True
        assert kathara_patch.allow_privileged_without_root(is_admin=True) is False

    def test_no_docker_disables_bypass(self, monkeypatch) -> None:
        monkeypatch.setattr(kathara_patch, "docker_engine_reachable", lambda: False)

        assert kathara_patch.allow_privileged_without_root(is_admin=False) is False


def test_network_list_skips_networks_removed_during_teardown() -> None:
    """A network removed between list and reload is gone, not an error."""
    from types import SimpleNamespace

    from docker.errors import NotFound
    from Kathara.manager.docker.DockerLink import DockerLink

    kathara_patch.patch_kathara_network_list_not_found()

    def network(name: str, removed: bool = False):
        def reload() -> None:
            if removed:
                raise NotFound(f"network {name} not found")

        return SimpleNamespace(name=name, reload=reload)

    calls = []

    def list_networks(**kwargs):
        calls.append(kwargs)
        return [network("kept"), network("gone", removed=True)]

    link = SimpleNamespace(
        client=SimpleNamespace(networks=SimpleNamespace(list=list_networks))
    )
    found = DockerLink.get_links_api_objects_by_filters(link, lab_hash="h", user="u")
    assert [net.name for net in found] == ["kept"]
    assert calls == [{"filters": {"label": ["app=kathara", "user=u", "lab_hash=h"]}}]
