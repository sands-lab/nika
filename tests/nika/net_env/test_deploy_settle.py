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

    def _build_runtime(self):
        return _Runtime(True)


class _StartupEnv(_BareEnv):
    def startup_verify_lab(self) -> dict:
        return {"verified": True}


class _VerifyEnv(_BareEnv):
    def verify_lab(self) -> dict:
        return {"verified": True}


def test_deploy_skips_settle_when_startup_verify_exists(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    _StartupEnv().deploy()
    assert slept == []


def test_deploy_skips_settle_when_verify_lab_exists(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    _VerifyEnv().deploy()
    assert slept == []


def test_deploy_settles_without_readiness_verifier(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    _BareEnv().deploy()
    assert slept == [5.0]


def test_deploy_skips_settle_when_lab_already_exists(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)

    class Existing(_BareEnv):
        def _build_runtime(self):
            return _Runtime(False)

    Existing().deploy()
    assert slept == []


def test_deploy_sets_container_scoped_rp_filter_without_overwriting_existing() -> None:
    class _FakeMachine:
        def __init__(self, sysctls: dict[str, int] | None = None) -> None:
            self.meta = {"sysctls": dict(sysctls or {})}
            self.calls: list[tuple[str, str]] = []

        def add_meta(self, name: str, value: str) -> None:
            self.calls.append((name, value))
            if name == "sysctl":
                key, val = value.split("=", 1)
                self.meta["sysctls"][key] = int(val)

    plain = _FakeMachine({"net.ipv4.fib_multipath_hash_policy": 1})
    custom = _FakeMachine({"net.ipv4.conf.all.rp_filter": 1})
    minimal = object()

    class _KatharaEnv(_StartupEnv):
        def __init__(self) -> None:
            super().__init__()
            self.lab = type(
                "Lab", (), {"machines": {"r1": plain, "r2": custom, "r3": minimal}}
            )()

    _KatharaEnv().deploy()

    assert plain.meta["sysctls"] == {
        "net.ipv4.fib_multipath_hash_policy": 1,
        "net.ipv4.conf.all.rp_filter": 0,
        "net.ipv4.conf.default.rp_filter": 0,
    }
    assert custom.meta["sysctls"] == {
        "net.ipv4.conf.all.rp_filter": 1,
        "net.ipv4.conf.default.rp_filter": 0,
    }
