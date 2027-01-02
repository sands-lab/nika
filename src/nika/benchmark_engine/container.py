"""Build and run benchmark engine containers (contract B).

A release that pins a benchmark engine runs on a container built from its
release tag. The container shares the host's Docker daemon, network
namespaces, and NIKA state with the frontend, so environments, sessions, and
trial directories look the same as when the current NIKA's engine runs them in
process.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nika import config as nika_config
from nika.config import ENV_STATE_DIR
from nika.engine_protocol import (
    ENGINE_TOKEN_HEADER,
    EngineError,
)
from nika.utils.errors import NikaEngineError

ENGINE_IMAGE_REPO = "nika/benchmark-engine"
COMMIT_LABEL = "org.sands-lab.nika.commit"
RUN_LABEL = "org.sands-lab.nika.engine-run"
DOCKERFILE = "src/nika/benchmark_engine/docker/Dockerfile"
ENV_ENGINE_TOKEN = "NIKA_ENGINE_TOKEN"
_READY_TIMEOUT_SEC = 120.0
_LOGS_TIMEOUT_SEC = 15.0
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


class EngineContainerError(NikaEngineError, RuntimeError):
    """A benchmark engine image could not be built or its container started."""


def _run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)


def _release_for_engine_ref(ref: str, repo_root: Path) -> str | None:
    """Find a local release version whose manifest pins ``ref``, if any."""
    import yaml

    releases_root = repo_root / "benchmark" / "releases"
    if not releases_root.is_dir():
        return None
    for manifest in sorted(releases_root.glob("*/RELEASE.yaml")):
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - best-effort lookup for auto-fetch
            continue
        engine = data.get("engine") if isinstance(data, dict) else None
        if isinstance(engine, dict) and str(engine.get("tag") or "") == ref:
            return manifest.parent.name
    return None


def _fetch_engine_ref(ref: str, repo_root: Path, release: str | None) -> None:
    """Try a shallow fetch from ``origin`` for a missing pinned engine ref."""
    candidates: list[str] = []
    if release:
        candidates.append(f"refs/heads/release/{release}")
        candidates.append(f"refs/tags/v{release}:refs/tags/v{release}")
    if _FULL_SHA_RE.fullmatch(ref):
        candidates.append(ref)
    else:
        tag_spec = f"refs/tags/{ref}:refs/tags/{ref}"
        if tag_spec not in candidates:
            candidates.append(tag_spec)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for spec in candidates:
        try:
            fetched = _run(
                ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", spec],
                cwd=repo_root,
                env=env,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            continue
        if fetched.returncode == 0:
            check = _run(
                ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
                cwd=repo_root,
            )
            if check.returncode == 0:
                return


def git_commit(ref: str) -> str:
    repo_root = nika_config.REPO_ROOT
    result = _run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repo_root)
    release: str | None = None
    if result.returncode != 0:
        release = _release_for_engine_ref(ref, repo_root)
        _fetch_engine_ref(ref, repo_root, release)
        result = _run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repo_root
        )
    if result.returncode != 0:
        branch_hint = f"release/{release}" if release else "release/<version>"
        raise EngineContainerError(
            f"Git ref {ref!r} not found in {repo_root}. Fetch the release branch "
            f"(git fetch origin {branch_hint}) and retry."
        )
    return result.stdout.strip()


def _commit_date(commit: str) -> str:
    raw = _run(["git", "cat-file", "-p", commit], cwd=nika_config.REPO_ROOT)
    parents: list[str] = []
    if raw.returncode == 0:
        for line in raw.stdout.splitlines():
            if not line:
                break
            if line.startswith("parent "):
                parents.append(line.split()[1])
    if len(parents) > 1:
        for parent in parents:
            exists = _run(
                ["git", "cat-file", "-e", f"{parent}^{{commit}}"],
                cwd=nika_config.REPO_ROOT,
            )
            if exists.returncode != 0:
                _run(
                    ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", parent],
                    cwd=nika_config.REPO_ROOT,
                )
    best_epoch = -1
    best_iso = ""
    for rev in (commit, *parents):
        result = _run(
            ["git", "show", "-s", "--format=%ct %cI", rev],
            cwd=nika_config.REPO_ROOT,
        )
        if result.returncode != 0:
            continue
        text = result.stdout.strip()
        parts = text.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            epoch = int(parts[0])
            if epoch > best_epoch:
                best_epoch = epoch
                best_iso = parts[1]
        elif not best_iso and text:
            best_iso = text
    return best_iso


def image_label(image: str, label: str) -> str | None:
    result = _run(["docker", "image", "inspect", image, "--format", "{{json .}}"])
    if result.returncode != 0:
        return None
    labels = (json.loads(result.stdout).get("Config") or {}).get("Labels") or {}
    return labels.get(label)


def engine_image_commit(image: str) -> str | None:
    return image_label(image, COMMIT_LABEL)


def image_id(image: str) -> str | None:
    result = _run(["docker", "image", "inspect", image, "--format", "{{.Id}}"])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def build_engine_image(ref: str) -> str:
    """Build the benchmark engine image of Git *ref*; return its local name.

    The build context is ``git archive`` of the commit, so uncommitted changes
    never reach an engine image.
    """
    commit = git_commit(ref)
    image = f"{ENGINE_IMAGE_REPO}:{re.sub(r'[^A-Za-z0-9_.-]', '-', ref)[:128]}"
    with tempfile.TemporaryDirectory(prefix="nika-engine-") as tmp:
        archive = subprocess.Popen(
            ["git", "archive", "--format=tar", commit],
            cwd=nika_config.REPO_ROOT,
            stdout=subprocess.PIPE,
        )
        assert archive.stdout is not None
        try:
            try:
                extract = subprocess.Popen(
                    ["tar", "-x", "-C", tmp],
                    stdin=archive.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            finally:
                # Close the parent read end so early tar exit sends SIGPIPE to git archive.
                archive.stdout.close()
            try:
                extract.communicate()
            except BaseException:
                if extract.poll() is None:
                    extract.terminate()
                    try:
                        extract.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        extract.kill()
                        extract.wait()
                raise
            if extract.returncode != 0 and archive.poll() is None:
                archive.terminate()
            try:
                archive.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                archive.kill()
                archive.wait()
        except BaseException:
            if archive.poll() is None:
                archive.terminate()
                try:
                    archive.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    archive.kill()
                    archive.wait()
            raise
        if archive.returncode != 0 or extract.returncode != 0:
            raise EngineContainerError(f"Could not export {ref} ({commit}).")
        if not (Path(tmp) / DOCKERFILE).is_file():
            raise EngineContainerError(
                f"{ref} ({commit[:12]}) has no benchmark engine ({DOCKERFILE})."
            )
        build = subprocess.run(
            [
                "docker",
                "build",
                "-f",
                str(Path(tmp) / DOCKERFILE),
                "--build-arg",
                f"NIKA_COMMIT={commit}",
                "--build-arg",
                f"NIKA_COMMIT_DATE={_commit_date(commit)}",
                "--label",
                f"{COMMIT_LABEL}={commit}",
                "-t",
                image,
                tmp,
            ],
            check=False,
        )
    if build.returncode != 0:
        raise EngineContainerError(f"Building the benchmark engine of {ref} failed.")
    return image


def resolve_engine_image(engine: dict[str, Any]) -> str:
    """Return a local image for a manifest's ``engine`` block.

    Uses ``engine.image`` when it is present locally or can be pulled, and
    otherwise builds the image from ``engine.tag``.
    """
    image = engine.get("image")
    if image and (image_id(image) or _run(["docker", "pull", image]).returncode == 0):
        return str(image)
    tag = engine.get("tag")
    if not tag:
        raise EngineContainerError(
            f"Benchmark engine image {image!r} is unavailable and the manifest "
            "names no tag to build it from."
        )
    local = f"{ENGINE_IMAGE_REPO}:{tag}"
    if engine_image_commit(local) == git_commit(str(tag)):
        return local
    return build_engine_image(str(tag))


@dataclass
class EngineContainer:
    name: str
    container_id: str
    image: str
    image_id: str
    base_url: str
    token: str = field(repr=False)


def prepare_engine_images(container: EngineContainer, images: list[str]) -> None:
    """Use only the running image's build recipes and Docker client.

    The first release checks upstream digests and builds local tags on deploy.
    Later engines ship the general lab image builder.
    """
    script = """
import sys
from importlib.util import find_spec

if find_spec("nika.benchmark_engine.images"):
    from nika.benchmark_engine.images import ensure_lab_images
    ensure_lab_images()
else:
    from nika.net_env.utils.kathara.docker_files.docker_images import ensure_nika_docker_images
    ensure_nika_docker_images(sys.argv[1:])
"""
    result = _run(
        [
            "docker",
            "exec",
            "--user",
            str(os.getuid()),
            "--env",
            "HOME=/home/nika" if os.getuid() else "HOME=/root",
            container.container_id,
            "python",
            "-c",
            script,
            *images,
        ]
    )
    if result.returncode:
        raise EngineContainerError(
            f"Engine {container.image_id} could not prepare required lab images {images}: {result.stderr.strip()}"
        )


def describe_release_task(
    pin: dict[str, Any], release: str, split: str, task_id: str
) -> str:
    """Ask the solver shipped with the injector to render its own task preview."""
    from nika.utils.logger import ENV_ENGINE_SERVER

    image = resolve_engine_image(pin)
    result = _run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            # Constructing an offline topology queries the local Docker daemon.
            *_bind("/var/run/docker.sock"),
            "-e",
            f"{ENV_ENGINE_SERVER}=1",
            "--entrypoint",
            "nika",
            image,
            "benchmark",
            "describe",
            task_id,
            "--release",
            release,
            "--split",
            split,
            "--oracle",
        ]
    )
    if result.returncode:
        raise EngineContainerError(
            f"Could not describe {task_id} on {release}: {result.stderr.strip()}"
        )
    return result.stdout.rstrip()


def _free_port() -> int:
    from nika.utils.net import pick_free_port

    return pick_free_port("127.0.0.1")


def _bind(source: Path | str, target: Path | str | None = None, *, ro=False) -> list:
    spec = f"type=bind,src={source},dst={target or source}"
    return ["--mount", spec + (",readonly" if ro else "")]


def _docker_run_args(
    image: str,
    *,
    name: str,
    run_id: str,
    results_root: Path,
    port: int,
    token: str,
    results_path: Path | None = None,
) -> list[str]:
    state_root = nika_config.state_dir()
    runtime_root = nika_config.runtime_dir()
    cache_root = nika_config.cache_dir()
    for path in (runtime_root, cache_root, results_root):
        path.mkdir(parents=True, exist_ok=True)
    clab_dir = nika_config.clab_runtime_root(create=True)
    if clab_dir is None:
        raise EngineError("Containerlab runtime directory disappeared before mount")
    args = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        f"{RUN_LABEL}={run_id}",
        # Containerlab and Kathara need the host's network and process
        # namespaces and full privileges, as on a host install.
        "--network",
        "host",
        "--pid",
        "host",
        "--privileged",
        "-e",
        f"{ENV_STATE_DIR}={state_root}",
        "-e",
        f"NIKA_UID={os.getuid()}",
        "-e",
        f"NIKA_GID={os.getgid()}",
        "-e",
        f"NIKA_USER={pwd.getpwuid(os.getuid()).pw_name}",
        "-e",
        f"{ENV_ENGINE_TOKEN}={token}",
        *_bind("/var/run/docker.sock"),
        *_bind(runtime_root),
        *_bind(cache_root),
        *_bind(results_root, results_path),
        *_bind(clab_dir),
        *_bind("/lib/modules", ro=True),
    ]
    # The engine runs its own Dockerfiles against the host's Docker daemon.
    # Expose the local client's BuildKit plugin even for prebuilt images.
    plugin = _run(
        [
            "docker",
            "info",
            "--format",
            '{{range .ClientInfo.Plugins}}{{if eq .Name "buildx"}}{{.Path}}{{end}}{{end}}',
        ]
    )
    buildx = Path(plugin.stdout.strip())
    if plugin.returncode == 0 and buildx.is_absolute() and buildx.is_file():
        args += _bind(
            buildx.resolve(), "/usr/libexec/docker/cli-plugins/docker-buildx", ro=True
        )
    if Path("/var/run/netns").is_dir():
        args += [
            "--mount",
            "type=bind,src=/var/run/netns,dst=/var/run/netns,bind-propagation=rshared",
        ]
    kathara_conf = Path.home() / ".config" / "kathara.conf"
    if kathara_conf.is_file():
        args += _bind(kathara_conf, "/run/nika/kathara.conf", ro=True)
    # The image's entrypoint starts the engine service with these flags.
    return args + [
        image,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--parent-pid",
        str(os.getpid()),
    ]


def wait_engine_ready(container: EngineContainer) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_SEC
    request = urllib.request.Request(
        f"{container.base_url}/health", headers={ENGINE_TOKEN_HEADER: container.token}
    )
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(request, timeout=2.0):
                return
        except (urllib.error.URLError, OSError):
            pass
        state = _run(["docker", "inspect", "-f", "{{.State.Running}}", container.name])
        if state.stdout.strip() != "true":
            break
        time.sleep(0.5)
    try:
        logs = _run(
            ["docker", "logs", "--tail", "40", container.name],
            timeout=_LOGS_TIMEOUT_SEC,
        )
        detail = (logs.stdout + logs.stderr).strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        detail = f"(could not read container logs: {exc})"
    raise EngineContainerError(
        f"Benchmark engine container {container.name} did not become ready.\n" + detail
    )


@contextmanager
def engine_container(
    image: str,
    *,
    run_id: str,
    results_root: Path,
    results_path: Path | None = None,
    fenced: bool = True,
) -> Iterator[EngineContainer]:
    """Run one benchmark engine container for a run, then stop it.

    The container's log is appended to ``benchmark_engine.log`` in
    *results_root*, after the logs of earlier containers for the same results.
    The engine sees *results_root* at *results_path*, by default the same
    path; NIKA Remote mounts a lab-host folder at the agent host's results
    path, so the trial paths the frontend sends stay valid. The engine also
    exits by itself when this process ends.
    """
    with starting_engine_container(
        image, run_id=run_id, results_root=results_root, results_path=results_path
    ) as container:
        wait_engine_ready(container)
        if fenced:
            from nika.benchmark_engine.fence import fenced_engine_proxy

            with fenced_engine_proxy(
                container.base_url, token=container.token
            ) as proxy:
                container.base_url = proxy.base_url
                yield container
        else:
            yield container


@contextmanager
def starting_engine_container(
    image: str, *, run_id: str, results_root: Path, results_path: Path | None = None
) -> Iterator[EngineContainer]:
    """Give the owner the container ID before it calls wait_engine_ready."""
    port = _free_port()
    token = secrets.token_urlsafe(32)
    name = f"nika-engine-{run_id}-{secrets.token_hex(3)}"
    resolved = image_id(image)
    if not resolved:
        raise EngineContainerError(f"Benchmark engine image {image!r} is unavailable")
    args = _docker_run_args(
        resolved,
        name=name,
        run_id=run_id,
        results_root=results_root,
        port=port,
        token=token,
        results_path=results_path,
    )
    started = _run(args)
    if started.returncode != 0:
        raise EngineContainerError(
            f"Could not start the benchmark engine container: {started.stderr.strip()}"
        )
    container = EngineContainer(
        name=name,
        container_id=started.stdout.strip(),
        image=image,
        image_id=resolved,
        base_url=f"http://127.0.0.1:{port}",
        token=token,
    )
    try:
        yield container
    finally:
        container_id = container.container_id
        try:
            try:
                logs = _run(["docker", "logs", name], timeout=_LOGS_TIMEOUT_SEC)
                output = logs.stdout + logs.stderr
            except (subprocess.TimeoutExpired, OSError) as exc:
                output = (
                    f"[docker logs failed or timed out after "
                    f"{_LOGS_TIMEOUT_SEC:g}s: {exc}]\n"
                )
            try:
                with (results_root / "benchmark_engine.log").open(
                    "a", encoding="utf-8"
                ) as log:
                    log.write(output)
            except OSError:
                pass
        finally:
            remove_engine_container(container_id)


def remove_engine_container(container_id: str) -> None:
    """Stop and verify removal by immutable ID, including retries."""
    if not container_id:
        raise EngineContainerError("Missing container ID")
    try:
        stopped = _run(["docker", "stop", "--time", "30", container_id], timeout=40.0)
        stop_detail = stopped.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        stop_detail = str(exc)
    deadline = time.monotonic() + 30.0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            state = _run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    f"id={container_id}",
                ],
                timeout=min(10.0, remaining),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise EngineContainerError(
                f"Could not confirm removal of engine container {container_id}: {exc}"
            ) from exc
        if state.returncode != 0:
            raise EngineContainerError(
                f"Could not confirm removal of engine container {container_id}: "
                f"{state.stderr.strip()}"
            )
        if not state.stdout.strip():
            break
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    else:
        raise EngineContainerError(
            f"Engine container {container_id} still exists after waiting 30s "
            f"for removal. docker stop: {stop_detail or 'no error message'}"
        )
