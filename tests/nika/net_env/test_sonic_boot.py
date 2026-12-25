"""SONiC-VS boot readiness and image preparation (no Docker)."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from nika.net_env.utils.sonic import common
from nika.net_env.utils.sonic.common import (
    BOOT_SERVICES,
    _boot_state,
    ensure_sonic_image,
)
from nika.platforms.sonic.common import IMAGE, SOURCE_IMAGE

pytestmark = pytest.mark.unit


def _status(start_sh: str, *services: tuple[str, str], start_extra: str = "") -> str:
    lines = []
    for name, state in (("start.sh", start_sh), *services):
        if name == "start.sh" and state == "EXITED":
            lines.append(f"{name:32} EXITED    Oct 31 06:00 PM{start_extra}")
        elif state == "RUNNING":
            lines.append(f"{name:32} RUNNING   pid 8, uptime 0:00:40")
        else:
            lines.append(f"{name:32} {state}")
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("start_sh", "last_state", "expected"),
    [
        ("EXITED", "RUNNING", "ready"),
        ("EXITED", None, "booting"),
        ("EXITED", "STARTING", "booting"),
        ("EXITED", "BACKOFF", "booting"),
        ("EXITED", "FATAL", "failed"),
        ("EXITED", "STOPPED", "failed"),
        ("EXITED", "EXITED", "failed"),
        ("RUNNING", "RUNNING", "booting"),
    ],
)
def test_boot_state_follows_start_script_and_service_status(
    start_sh: str, last_state: str | None, expected: str
) -> None:
    extra = () if last_state is None else ((BOOT_SERVICES[-1], last_state),)
    start_extra = "   (exit status 1)" if start_sh == "EXITED" else ""
    running = tuple((name, "RUNNING") for name in BOOT_SERVICES[:-1])
    output = _status(start_sh, *running, *extra, start_extra=start_extra)
    runtime = SimpleNamespace(exec=lambda *args, **kwargs: output)
    assert _boot_state(runtime, "r1") == expected


@pytest.mark.parametrize("present", [[True], [False, True]])
def test_ensure_sonic_image_reuses_tag_before_or_after_lock(
    monkeypatch, tmp_path, present
) -> None:
    monkeypatch.setattr("nika.config.cache_dir", lambda: tmp_path)
    exists = Mock(side_effect=present)
    run = Mock()
    monkeypatch.setattr(common, "image_exists", exists)
    monkeypatch.setattr(common.subprocess, "run", run)

    ensure_sonic_image()

    assert exists.call_count == len(present)
    assert (tmp_path / "vendor" / "sonic" / "image.lock").exists() == (
        len(present) == 2
    )
    run.assert_not_called()


def test_ensure_sonic_image_pulls_amd64_digest_and_tags_locally(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("nika.config.cache_dir", lambda: tmp_path)
    monkeypatch.setattr(common, "image_exists", lambda image: False)
    run = Mock()
    monkeypatch.setattr(common.subprocess, "run", run)

    ensure_sonic_image()

    assert run.call_args_list == [
        call(["docker", "pull", "--platform", "linux/amd64", SOURCE_IMAGE], check=True),
        call(["docker", "tag", SOURCE_IMAGE, IMAGE], check=True),
    ]


def test_ensure_sonic_image_does_not_tag_after_failed_pull(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("nika.config.cache_dir", lambda: tmp_path)
    monkeypatch.setattr(common, "image_exists", lambda image: False)
    pull = ["docker", "pull", "--platform", "linux/amd64", SOURCE_IMAGE]
    run = Mock(side_effect=subprocess.CalledProcessError(1, pull))
    monkeypatch.setattr(common.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        ensure_sonic_image()

    run.assert_called_once_with(pull, check=True)
