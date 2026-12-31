"""Stage the frozen Python packages of an agent environment.

Each agent names a requirement set (``AgentSpec.requirements``) under
``requirements/``: exact pins of its packages for the sandbox's Python. The host
downloads the wheels once per set into ``.nika_cache/agent-wheels/<set>``
and copies them into the workspace, where the sandbox installs them offline.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypeGuard
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from nika.config import cache_dir
from nika.utils.locks import host_file_lock

# Names inside the agent workspace.
WHEEL_DIRNAME = ".wheels"
REQUIREMENTS_FILENAME = "requirements.txt"
REQUIREMENTS_DIR = Path(__file__).resolve().parent / "requirements"


def _wheel_cache() -> Path:
    return cache_dir() / "agent-wheels"


_TARGET_PYTHON = "3.14"
# Virtualenv for an agent whose ``requires_python`` excludes the template's
# Python; uv (preinstalled in the templates) provides a matching interpreter.
_AGENT_VENV = "$HOME/.agent-venv"
_VENV_PYTHON = f'"{_AGENT_VENV}/bin/python"'


# glibc of the sandbox templates is 2.43; wheels built for older glibc run too.
_MANYLINUX_VERSIONS = ("2_17", "2_28", "2_34")


def _target_platforms() -> list[str]:
    """Wheel platform tags for the microVM, which shares the host architecture."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        raise RuntimeError(f"Unsupported host architecture for agent wheels: {machine}")
    # pip also expands manylinux2014 into its older x86 aliases.
    tags = [f"manylinux2014_{arch}"]
    tags.extend(f"manylinux_{version}_{arch}" for version in _MANYLINUX_VERSIONS)
    if arch == "x86_64":
        tags.extend(("manylinux2010_x86_64", "manylinux1_x86_64"))
    return tags


def requirements_file(name: str) -> Path:
    path = REQUIREMENTS_DIR / f"{name}.txt"
    if not path.is_file():
        raise RuntimeError(f"Missing agent requirement set: {path}")
    return path


def load_requirements(name: str) -> tuple[str, ...]:
    """Return the frozen ``pkg==version`` pins of requirement set *name*."""
    path = requirements_file(name)
    reqs: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not re.fullmatch(r"[\w.-]+==[\w.+!-]+", line, re.ASCII):
            raise RuntimeError(
                f"Agent requirements must be exact pins (pkg==version), got: "
                f"{line!r} in {path}"
            )
        reqs.append(line)
    if not reqs:
        raise RuntimeError(f"Agent requirement set is empty: {path}")
    return tuple(reqs)


def wheel_dir(workspace_dir: Path) -> Path:
    return workspace_dir.resolve() / WHEEL_DIRNAME


def run_package_command(
    cmd: list[str], *, timeout: int = 900, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Bound host package setup, including helpers that inherit its pipes."""
    environment = {
        **os.environ,
        **(env or {}),
        "PIP_CACHE_DIR": str(cache_dir() / "pip"),
        "UV_CACHE_DIR": str(cache_dir() / "uv"),
        "npm_config_cache": str(cache_dir() / "npm"),
        "NPM_CONFIG_CACHE": str(cache_dir() / "npm"),
    }
    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise RuntimeError(
                f"Sandbox package command timed out after {timeout}s: {shlex.join(cmd)}"
            ) from exc
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _host_pip() -> list[str]:
    """Command that runs pip on the host (uv venvs often omit pip).

    A system interpreter with pip, else pip run by ``uvx``.
    """
    for candidate in (
        "/usr/bin/python3",
        shutil.which("python3") or "",
    ):
        if not candidate or not Path(candidate).is_file():
            continue
        probe = run_package_command([candidate, "-m", "pip", "--version"], timeout=15)
        if probe.returncode == 0:
            return [candidate, "-m", "pip"]
    if uvx := shutil.which("uvx"):
        return [uvx, "--from", "pip", "pip"]
    raise RuntimeError(
        "No host pip is available to download agent wheels. Install pip for "
        "/usr/bin/python3 or uv, or disable nika.sandbox.offline_sdk_wheels to "
        "install from PyPI in-sandbox."
    )


def _wheel_paths(
    directory: Path, pins: tuple[str, ...], platforms: list[str]
) -> list[Path]:
    """Select only complete, target-compatible wheels for this frozen set."""
    version = tuple(map(int, _TARGET_PYTHON.split(".")))
    abi = "cp" + _TARGET_PYTHON.replace(".", "")
    supported = set(cpython_tags(version, [abi], platforms))
    supported.update(compatible_tags(version, abi, platforms))
    missing = {
        (canonicalize_name(name), Version(value))
        for name, value in (pin.split("==") for pin in pins)
    }
    found = []
    for path in sorted(directory.glob("*.whl")):
        try:
            name, v, _, tags = parse_wheel_filename(path.name)
        except ValueError:
            continue
        if (name, v) not in missing or not tags & supported or path.is_symlink():
            continue
        try:
            with ZipFile(path) as archive:
                distribution, version_tag, _ = path.name.split("-", 2)
                prefix = f"{distribution}-{version_tag}.dist-info/"
                archive.getinfo(prefix + "WHEEL")
                metadata = BytesHeaderParser(policy=policy.default).parsebytes(
                    archive.read(prefix + "METADATA")
                )
                if (
                    canonicalize_name(metadata.get("Name", "")),
                    Version(metadata.get("Version", "")),
                ) != (name, v):
                    continue
                if archive.testzip() is not None:
                    continue
        except (
            OSError,
            BadZipFile,
            EOFError,
            KeyError,
            RuntimeError,
            ValueError,
            ZlibError,
        ):
            continue
        missing.remove((name, v))
        found.append(path)
    return [] if missing else found


def _pip_download(dest: Path, name: str, platforms: list[str]) -> None:
    cmd = [
        *_host_pip(),
        "download",
        "--dest",
        str(dest),
        "--python-version",
        _TARGET_PYTHON,
        *(arg for tag in platforms for arg in ("--platform", tag)),
        "--implementation",
        "cp",
        "--abi",
        f"cp{_TARGET_PYTHON.replace('.', '')}",
        "--only-binary=:all:",
        "--retries",
        "10",
        "--timeout",
        "120",
        "-r",
        str(requirements_file(name)),
    ]
    # Avoid picking up the active uv venv which may lack pip.
    proc = run_package_command(cmd, env={"VIRTUAL_ENV": "", "PYTHONPATH": ""})
    if proc.returncode != 0:
        raise RuntimeError(
            "Failed to download agent wheels for sandbox install.\n"
            f"command: {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )


def stage_wheels(workspace_dir: Path, name: str) -> Path:
    """Stage verified wheels into the caller’s exclusively owned workspace."""
    cache = _wheel_cache() / name
    dest = wheel_dir(workspace_dir)
    pins = load_requirements(name)
    platforms = _target_platforms()

    def copy_wheels(paths: list[Path]) -> Path:
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        for path in paths:
            shutil.copyfile(path, dest / path.name)
        return dest

    lock = _wheel_cache() / f".{name}.lock"
    with host_file_lock(lock, shared=True):
        paths = _wheel_paths(cache, pins, platforms)
        if paths:
            return copy_wheels(paths)

    with host_file_lock(lock):
        # Another caller may already have refreshed the cache.
        paths = _wheel_paths(cache, pins, platforms)
        if not paths:
            with TemporaryDirectory(dir=_wheel_cache()) as stage:
                tmp = Path(stage)
                _pip_download(tmp, name, platforms)
                paths = _wheel_paths(tmp, pins, platforms)
                if not paths:
                    raise RuntimeError(f"Incomplete agent wheel download for {name}")
                cache.mkdir(exist_ok=True)
                paths = [path.replace(cache / path.name) for path in paths]
        return copy_wheels(paths)


def stage_requirements(workspace_dir: Path, name: str) -> Path:
    """Copy requirement set *name* into *workspace_dir* as ``requirements.txt``."""
    dest = workspace_dir.resolve() / REQUIREMENTS_FILENAME
    shutil.copyfile(requirements_file(name), dest)
    return dest


def pip_install_command(workspace: str, *, offline: bool) -> str:
    """Return the pip command that installs the staged pins inside a sandbox.

    *workspace* is where the staged workspace (requirements and, when
    *offline*, ``.wheels``) appears inside the sandbox.
    """
    options = (
        ["--no-index", f"--find-links={workspace}/{WHEEL_DIRNAME}"]
        if offline
        else ["--retries", "10", "--timeout", "120"]
    )
    command = shlex.join(
        [
            "pip3",
            "install",
            "--break-system-packages",
            *options,
            "-r",
            f"{workspace}/{REQUIREMENTS_FILENAME}",
        ]
    )
    return f"cd {shlex.quote(workspace)} && {command}"


def packages_install_command(packages: Sequence[str]) -> str:
    """Return the pip command that installs extra *packages* from PyPI."""
    return (
        "pip3 install --break-system-packages --retries 10 --timeout 120 "
        + " ".join(shlex.quote(package) for package in packages)
    )


def checked_packages(packages: Sequence[str]) -> tuple[str, ...]:
    """Each install entry is a package requirement, never a pip command or flag."""
    for package in packages:
        try:
            # pip accepts standalone remote archive and VCS references too.
            if re.fullmatch(r"(?:git\+)?(?:https?|ssh)://[^/\s]+/\S+", package):
                continue
            Requirement(package)
        except InvalidRequirement:
            raise ValueError(
                "Expected a Python package requirement such as 'requests>=2'."
            ) from None
    return tuple(packages)


def check_requires_python(value: str | None, *, where: str) -> str | None:
    """Return *value* if it is a valid PEP 440 specifier set; raise otherwise."""
    if value is None:
        return None
    try:
        if not isinstance(value, str):
            raise TypeError
        SpecifierSet(value)
    except (InvalidSpecifier, TypeError) as exc:
        raise ValueError(
            f"{where}: requires-python {value!r} is not a version specifier "
            "such as '>=3.12,<3.14'."
        ) from exc
    return value


def needs_agent_venv(requires_python: str | None) -> TypeGuard[str]:
    """Whether *requires_python* excludes the sandbox template's Python."""
    if not requires_python:
        return False
    return not SpecifierSet(requires_python).contains(_TARGET_PYTHON)


def venv_install_commands(
    requires_python: str,
    *,
    requirements_file: str | None = None,
    packages: Sequence[str] = (),
    no_cache: bool = False,
) -> list[str]:
    """Commands that create :data:`_AGENT_VENV` and install the agent into it.

    uv picks or downloads an interpreter matching *requires_python*, then
    installs *requirements_file* and *packages* from PyPI: the offline wheels
    are built for the template's Python only.
    """
    install = "UV_HTTP_TIMEOUT=120 uv pip install"
    if no_cache:
        install += " --no-cache"
    install += f" --python {_VENV_PYTHON}"
    commands = [f'uv venv --python {shlex.quote(requires_python)} "{_AGENT_VENV}"']
    if requirements_file:
        commands.append(f"{install} -r {shlex.quote(requirements_file)}")
    if packages:
        commands.append(
            f"{install} " + " ".join(shlex.quote(package) for package in packages)
        )
    return commands


def runner_path_prefix(requires_python: str | None) -> str:
    """Shell prefix that puts the agent venv first on ``PATH``, if it has one."""
    if not needs_agent_venv(requires_python):
        return ""
    return f'PATH="{_AGENT_VENV}/bin:$PATH" '
