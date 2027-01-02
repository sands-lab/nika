"""Contract tests for agent wheel staging and requirement sets."""

from __future__ import annotations

import shlex
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from nika.agents.registry import BUILTIN_AGENTS
from nika.agents.sandbox import wheels
from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.sbx.wheels import install_agent_packages_in_sandbox
from nika.agents.sandbox.wheels import (
    WHEEL_DIRNAME,
    load_requirements,
    needs_agent_venv,
    runner_path_prefix,
    stage_wheels,
)

pytestmark = pytest.mark.unit


def test_offline_install_only_stages_matching_wheels(tmp_path, monkeypatch):
    workspace = tmp_path / "agent's code"
    cache = tmp_path / "cache"
    monkeypatch.setattr(wheels, "_wheel_cache", lambda: cache)
    monkeypatch.setattr(wheels, "REQUIREMENTS_DIR", tmp_path)
    (tmp_path / "example.txt").write_text("my-package==1.0\n")
    expected = "my_package-1.0-py3-none-any.whl"

    def download(dest, *_, name="my-package"):
        with ZipFile(dest / expected, "w") as z:
            z.writestr(
                "my_package-1.0.dist-info/METADATA", f"Name: {name}\nVersion: 1.0"
            )
            z.writestr("my_package-1.0.dist-info/WHEEL", "Wheel-Version: 1.0")
            z.writestr("module.py", "VALUE = 5")

    with patch.object(wheels, "_pip_download", side_effect=download) as fetch:
        staged = stage_wheels(workspace, "example")
        assert staged == workspace / WHEEL_DIRNAME
        saved = staged / expected
        for other in (
            "other_my_package-1.0-py3-none-any",
            "my_package-1.0-cp310-cp310-win_amd64",
            "my_package-2.0-py3-none-any",
        ):
            (cache / "example" / f"{other}.whl").write_bytes(saved.read_bytes())
        assert list(stage_wheels(workspace, "example").iterdir()) == [saved]
        # Two verified copies must be able to progress at the same time.
        barrier = threading.Barrier(2, timeout=10)
        copy = wheels.shutil.copyfile

        def concurrent_copy(source, target):
            barrier.wait()
            return copy(source, target)

        with (
            patch.object(wheels.shutil, "copyfile", concurrent_copy),
            ThreadPoolExecutor(2) as pool,
        ):
            copies = [
                pool.submit(stage_wheels, tmp_path / label, "example")
                for label in ("a", "b")
            ]
            for future in copies:
                assert (future.result() / expected).read_bytes() == saved.read_bytes()
        fetch.assert_called_once()
        original = saved.read_bytes()
        cached = cache / "example" / expected
        fetch.side_effect = None
        for invalid_name in ("other", "café", None):
            if invalid_name:
                download(cached.parent, name=invalid_name)
            else:
                # Keep the ZIP directory intact while breaking one member's checksum.
                cached.write_bytes(original.replace(b"VALUE = 5", b"VALUE = 0"))
            with pytest.raises(RuntimeError, match="Incomplete"):
                stage_wheels(workspace, "example")
            assert saved.read_bytes() == original


@pytest.mark.parametrize("offline", [True, False])
def test_frozen_install_precedes_extra_packages(tmp_path, offline):
    workspace = tmp_path / "agent's workspace"
    stage = workspace / WHEEL_DIRNAME
    stage.mkdir(parents=True)
    (stage / "pkg-1-py3-none-any.whl").touch()
    with patch("nika.agents.sandbox.sbx.wheels.run_sbx_checked") as run:
        install_agent_packages_in_sandbox(
            sandbox_name="agent-test",
            workspace_dir=workspace,
            requirements="runtime",
            packages=["nooa[mcp]==0.0.10"],
            offline=offline,
        )
    base, extra = (call.args[0] for call in run.call_args_list)
    assert base[:2] == ["exec", "agent-test"]
    command = shlex.split(base[-1])
    assert ("--no-index" in command) == offline
    assert (f"--find-links={stage}" in command) == offline
    assert command[-2:] == ["-r", str(workspace / "requirements.txt")]
    assert (workspace / "requirements.txt").is_file()
    assert shlex.split(extra[-1])[-1] == "nooa[mcp]==0.0.10"
    assert "--no-index" not in extra[-1]


@pytest.mark.parametrize(
    ("requires_python", "venv"),
    [(None, False), ("", False), (">=3.10", False), (">=3.12,<3.14", True)],
)
def test_agent_venv_only_when_template_python_does_not_fit(
    requires_python: str | None, venv: bool
) -> None:
    assert needs_agent_venv(requires_python) is venv
    assert bool(runner_path_prefix(requires_python)) is venv


@pytest.mark.parametrize(
    "name", sorted({spec.requirements for spec in BUILTIN_AGENTS} | {"langgraph"})
)
def test_agent_requirement_sets_are_exact_pins(name: str) -> None:
    pins = load_requirements(name)
    assert all("==" in req for req in pins)
    # Every agent environment can import the shared runtime (trace logging).
    assert any(req.startswith("langchain-core==") for req in pins)


def test_resolve_sandbox_config_offline_sdk_wheels_default_on() -> None:
    from nika.run_config.loader import set_run_config
    from nika.run_config.schema import RunConfig

    set_run_config(RunConfig())
    assert resolve_sandbox_config().offline_sdk_wheels is True

    set_run_config(
        RunConfig.model_validate({"nika": {"sandbox": {"offline_sdk_wheels": False}}})
    )
    assert resolve_sandbox_config().offline_sdk_wheels is False
    assert resolve_sandbox_config(offline_sdk_wheels=True).offline_sdk_wheels is True
