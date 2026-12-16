import time

import pytest

from nika.net_env.base import NetworkEnvBase

pytestmark = pytest.mark.unit


class _Runtime:
    def __init__(self, deployed: bool) -> None:
        self._deployed = deployed

    def deploy(self) -> bool:
        return self._deployed


class _BareEnv(NetworkEnvBase):
    def _ensure_runtime_files(self) -> None:
        return None

    def get_runtime(self):
        return _Runtime(True)


class _StartupEnv(_BareEnv):
    def startup_verify_lab(self) -> dict:
        return {"verified": True}


class _VerifyEnv(_BareEnv):
    def verify_lab(self) -> dict:
        return {"verified": True}


class _ExistingEnv(_BareEnv):
    def get_runtime(self):
        return _Runtime(False)


@pytest.mark.parametrize(
    "environment,expected_sleeps",
    [(_BareEnv, [5.0]), (_StartupEnv, []), (_VerifyEnv, []), (_ExistingEnv, [])],
)
def test_deploy_settles_only_new_labs_without_readiness_checks(
    monkeypatch, environment, expected_sleeps
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    environment().deploy()
    assert slept == expected_sleeps
