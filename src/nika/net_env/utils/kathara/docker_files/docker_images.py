"""Build, pull, and verify local NIKA Docker images via the Docker Python API."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from nika.config import cache_dir, owned_runtime_dir
from nika.platforms.sonic.common import IMAGE as SONIC_IMAGE
from nika.platforms.sonic.common import SOURCE_IMAGE as SONIC_SOURCE_IMAGE
from nika.runtime.shared.containers import docker_client
from nika.utils.locks import host_file_lock

_IMAGE_LOCK_DIR = Path("/tmp") / f"nika-image-locks-{os.getuid()}"
NIKA_IMAGE_PREFIX = "nika/"
DOCKER_FILES_DIR = Path(__file__).resolve().parent

# Locally built nika/* lab images keep the 0.2.0 tag matching release manifests.
# Dockerfiles reference other nika/* parents through this build arg.
NIKA_IMAGE_TAG = "0.2.0"
NIKA_IMAGE_TAG_ARG = "NIKA_IMAGE_TAG"
_BUILD_ARGS = {NIKA_IMAGE_TAG_ARG: NIKA_IMAGE_TAG}

# Labels on locally built nika/* images. The build hash covers the Dockerfile,
# its COPY/ADD sources, and the local parent image IDs, so a stale build is
# rebuilt after a Dockerfile change or a newer upstream parent pull.
IMAGE_LABEL = "io.nika.image"
BUILD_HASH_LABEL = "io.nika.build-hash"
_BUILD_HASH_VERSION = "2"


def nika_image(name: str) -> str:
    """Return the ``nika/<name>`` image reference for the current benchmark."""
    return f"{NIKA_IMAGE_PREFIX}{name}:{NIKA_IMAGE_TAG}"


# Core shared Dockerfiles under ``docker_files/``. Scenarios declare
# scenario-local Dockerfiles on ``NetEnvSpec.image_dockerfiles``.
NIKA_IMAGE_DOCKERFILES: dict[str, str] = {
    nika_image("frr"): "Dockerfile.frr",
    nika_image("base"): "Dockerfile.base",
    nika_image("nginx"): "Dockerfile.nginx",
    nika_image("onos"): "Dockerfile.onos",
    nika_image("fabric-controller"): "Dockerfile.fabric-controller",
    nika_image("tc-bpf"): "Dockerfile.tc-bpf",
    nika_image("skopeo"): "Dockerfile.skopeo",
    nika_image("k3s"): "Dockerfile.k3s",
    nika_image("p4"): "Dockerfile.p4",
    nika_image("telemetry-collector"): "Dockerfile.telemetry-collector",
}


_EXTRA_DOCKERFILE_PROVIDERS: list[Callable[[], dict[str, Path]]] = []


def register_image_dockerfile_provider(
    provider: Callable[[], dict[str, Path]],
) -> None:
    """Register an extra provider of locally buildable image Dockerfiles."""
    if provider not in _EXTRA_DOCKERFILE_PROVIDERS:
        _EXTRA_DOCKERFILE_PROVIDERS.append(provider)


def _discover_scenario_dockerfiles() -> dict[str, Path]:
    """Fallback scan of scenario-local ``Dockerfile.<name>`` files before ``net_env_pool`` loads."""
    net_env_root = DOCKER_FILES_DIR.parents[2]
    discovered: dict[str, Path] = {}
    if not net_env_root.is_dir():
        return discovered
    for scenario_dir in sorted(net_env_root.iterdir()):
        if not scenario_dir.is_dir() or not (scenario_dir / "scenario.py").is_file():
            continue
        for dockerfile in sorted(scenario_dir.rglob("Dockerfile.*")):
            if not dockerfile.is_file():
                continue
            suffix = dockerfile.name.removeprefix("Dockerfile.")
            if suffix:
                discovered[nika_image(suffix)] = dockerfile.resolve()
    return discovered


def all_image_dockerfiles() -> dict[str, Path]:
    """Return every locally buildable ``nika/*`` image mapped to its Dockerfile."""
    dockerfiles = {
        image: (DOCKER_FILES_DIR / name).resolve()
        for image, name in NIKA_IMAGE_DOCKERFILES.items()
    }
    if not _EXTRA_DOCKERFILE_PROVIDERS:
        dockerfiles.update(_discover_scenario_dockerfiles())
        return dockerfiles
    for provider in _EXTRA_DOCKERFILE_PROVIDERS:
        dockerfiles.update(
            {image: path.resolve() for image, path in provider().items()}
        )
    return dockerfiles


# Upstream images NIKA labs deploy directly, pinned to the last verified
# multi-arch index digest. Dockerfile FROM lines pin build parents the same way.
KATHARA_BASE_IMAGE = "kathara/base:latest@sha256:8a2e70ac8f51bb283b8549fd686f65f9a1ef4487fe2c81849cb74d301e61970b"
KATHARA_P4_IMAGE = "kathara/p4:latest@sha256:62d4511908530028e275420b644d05e45ed9b4f5d786b56a63b5fb287dcce6ef"
KATHARA_SDN_IMAGE = "kathara/sdn:latest@sha256:19cb5b383367e1d204e76f7e6e65753fbc947647747879f24883558a5c3fd8c5"

# Images whose upstream base (or binaries) are single-arch. Builds and pulls
# must target this platform so arm64 hosts do not produce mixed-arch layers.
# nika/onos is intentionally absent: it is built for the host arch (Kathara
# base + host-arch JRE + ONOS Java tree copied from the amd64 upstream image).
NIKA_IMAGE_PLATFORMS: dict[str, str] = {}

# Dockerfiles that COPY --from a foreign-arch stage need BuildKit.
NIKA_IMAGE_BUILDKIT: frozenset[str] = frozenset({nika_image("onos")})

_QEMU_X86_64_BINFMT = Path("/proc/sys/fs/binfmt_misc/qemu-x86_64")


def _local_image(image: str):
    """Look up the image only when a lab or an installer needs Docker."""
    from docker.errors import ImageNotFound

    try:
        return docker_client().images.get(docker_image_ref(image))
    except ImageNotFound:
        return None


def image_exists(image: str) -> bool:
    return _local_image(image) is not None


def _dockerfile_for_image(image: str) -> Path:
    known = all_image_dockerfiles()
    dockerfile = known.get(image)
    if dockerfile is None:
        suffix = image_repository(image).removeprefix(NIKA_IMAGE_PREFIX)
        dockerfile = (DOCKER_FILES_DIR / f"Dockerfile.{suffix}").resolve()
    if not dockerfile.is_file():
        raise FileNotFoundError(f"No Dockerfile for image {image}: {dockerfile}")
    return dockerfile


def _is_locally_buildable(image: str) -> bool:
    if image in all_image_dockerfiles():
        return True
    if not image.startswith(NIKA_IMAGE_PREFIX):
        return False
    try:
        _dockerfile_for_image(image)
        return True
    except FileNotFoundError:
        return False


def image_repository(ref: str) -> str:
    """Return ``ref`` without its tag and digest."""
    name = ref.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    return name


def docker_image_ref(image: str) -> str:
    """Use the repository and digest for pinned Docker API references."""
    if "@" not in image:
        return image
    return f"{image_repository(image)}@{image.split('@', 1)[1]}"


def _split_image_tag(image: str) -> tuple[str, str | None]:
    if ":" in image:
        repo, tag = image.rsplit(":", 1)
        return repo, tag
    return image, None


def _platform_for_image(image: str) -> str | None:
    return NIKA_IMAGE_PLATFORMS.get(image)


def _arch_from_platform(docker_platform: str) -> str:
    # linux/amd64 -> amd64; linux/arm64/v8 -> arm64
    parts = docker_platform.split("/")
    if len(parts) < 2:
        raise ValueError(f"Invalid Docker platform: {docker_platform}")
    return parts[1]


def host_machine_arch() -> str:
    """Return a Docker-style CPU arch for the host (amd64 / arm64 / …)."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    return machine


def host_can_run_amd64() -> bool:
    """Whether this host can execute linux/amd64 container binaries.

    Darwin (Docker Desktop / Rosetta) is treated as capable, matching Kathara.
    Linux arm64 requires qemu-x86_64 binfmt registration.
    """
    arch = host_machine_arch()
    if arch == "amd64":
        return True
    if platform.system() == "Darwin":
        return True
    return _QEMU_X86_64_BINFMT.is_file()


def _require_platform_support(image: str, docker_platform: str) -> None:
    target_arch = _arch_from_platform(docker_platform)
    if target_arch == "amd64" and not host_can_run_amd64():
        raise RuntimeError(
            f"Docker image {image} requires platform {docker_platform}, but this "
            f"host ({platform.system()} {host_machine_arch()}) cannot run amd64 "
            "containers. On Linux arm64, install qemu-user-static / binfmt "
            "(e.g. qemu-x86_64 under /proc/sys/fs/binfmt_misc) so Docker can "
            "emulate amd64; otherwise use an amd64 host or Docker Desktop on Mac."
        )


def image_architecture(image: str) -> str | None:
    """Return the local image Architecture attribute, or None if missing."""
    found = _local_image(image)
    return found.attrs.get("Architecture") if found is not None else None


def _assert_image_architecture(image: str, expected_arch: str) -> None:
    actual = image_architecture(image)
    if actual != expected_arch:
        raise RuntimeError(
            f"Docker image {image} Architecture is {actual!r}, expected "
            f"{expected_arch!r}. Rebuild with platform forcing "
            f"({NIKA_IMAGE_PLATFORMS.get(image) or expected_arch})."
        )


def _reuse_build(image: str, expected: str) -> bool:
    """Add a tag to an identical local build without changing other references."""
    repo, tag = _split_image_tag(image)
    for candidate in docker_client().images.list(name=repo):
        if (candidate.labels or {}).get(BUILD_HASH_LABEL) != expected:
            continue
        if not any(image_repository(ref) == repo for ref in candidate.tags):
            continue
        if not candidate.tag(repo, tag=tag):
            raise RuntimeError(f"Failed to tag Docker image {candidate.id} as {image}")
        return True
    return False


def _dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """Return ``(INSTRUCTION, arguments)`` pairs with continuations joined."""
    instructions: list[tuple[str, str]] = []
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        pending += line
        keyword, _, rest = pending.partition(" ")
        instructions.append((keyword.upper(), rest.strip()))
        pending = ""
    return instructions


def _from_parents(text: str, build_args: dict[str, str]) -> list[str]:
    args = dict(build_args)
    stages: set[str] = set()
    parents: list[str] = []
    for keyword, rest in _dockerfile_instructions(text):
        if keyword == "ARG" and "=" in rest:
            name, _, default = rest.partition("=")
            args.setdefault(name.strip(), default.strip())
        elif keyword == "FROM":
            tokens = [token for token in rest.split() if not token.startswith("--")]
            ref = re.sub(
                r"\$\{?(\w+)\}?",
                lambda match: args.get(match.group(1), match.group(0)),
                tokens[0],
            )
            if ref not in stages and ref != "scratch" and ref not in parents:
                parents.append(ref)
            if len(tokens) >= 3 and tokens[1].lower() == "as":
                stages.add(tokens[2])
    return parents


def dockerfile_parents(image: str) -> list[str]:
    """Return external ``FROM`` references of a buildable image (no stage names)."""
    text = _dockerfile_for_image(image).read_text(encoding="utf-8")
    return _from_parents(text, _BUILD_ARGS)


def _copy_sources(dockerfile: Path) -> list[Path]:
    files: list[Path] = []
    for keyword, rest in _dockerfile_instructions(
        dockerfile.read_text(encoding="utf-8")
    ):
        if keyword not in ("COPY", "ADD"):
            continue
        tokens = rest.split()
        if any(token.startswith("--from") for token in tokens):
            continue
        sources = [token for token in tokens if not token.startswith("--")][:-1]
        for source in sources:
            for match in sorted(dockerfile.parent.glob(source)):
                if match.is_dir():
                    files.extend(sorted(p for p in match.rglob("*") if p.is_file()))
                elif match.is_file():
                    files.append(match)
    return files


def canonical_image_digest(image: Any) -> str:
    """Return a Docker-store-independent SHA-256 digest for ``image``.

    Classic Docker stores report the config JSON digest in ``image.id``,
    whereas containerd-backed Docker stores report the OCI manifest/index
    digest for the exact same loaded tarball. Hashing the ordered RootFS
    layer diff_ids produces one deterministic ``sha256:...`` digest across
    both stores, falling back to ``image.id`` when RootFS metadata is absent.
    """
    attrs = getattr(image, "attrs", None)
    rootfs = attrs.get("RootFS") if isinstance(attrs, dict) else None
    layers = rootfs.get("Layers") if isinstance(rootfs, dict) else None
    if (
        isinstance(layers, (list, tuple))
        and layers
        and all(isinstance(layer, str) for layer in layers)
    ):
        payload = json.dumps(list(layers), separators=(",", ":")).encode("utf-8")
        return "sha256:" + hashlib.sha256(payload).hexdigest()
    return str(image.id)


def _local_image_id(image: str) -> str | None:
    found = _local_image(image)
    return canonical_image_digest(found) if found is not None else None


def image_build_hash(image: str) -> str | None:
    """Return the build-hash label of a local image, or None if absent."""
    found = _local_image(image)
    if found is None:
        return None
    return (found.labels or {}).get(BUILD_HASH_LABEL)


def build_hash(image: str) -> str:
    """Hash the Dockerfile, COPY sources and parent images by content."""
    dockerfile = _dockerfile_for_image(image)
    digest = hashlib.sha256()
    digest.update(
        f"{_BUILD_HASH_VERSION}\0{_platform_for_image(image) or ''}\0".encode()
    )
    digest.update(dockerfile.read_bytes())
    for path in _copy_sources(dockerfile):
        digest.update(f"\0{path.relative_to(dockerfile.parent)}\0".encode())
        digest.update(path.read_bytes())
    for local_ref in dockerfile_parents(image):
        name = (
            image_repository(local_ref)
            if _is_locally_buildable(local_ref)
            else local_ref
        )
        digest.update(f"\0{name}\0".encode())
        if "@sha256:" not in name:
            digest.update((_local_image_id(local_ref) or "missing").encode())
    return digest.hexdigest()


def build_nika_image(image: str, *, expected_hash: str | None = None) -> None:
    from docker.errors import BuildError

    dockerfile = _dockerfile_for_image(image)
    docker_platform = _platform_for_image(image)
    labels = {
        IMAGE_LABEL: image,
        BUILD_HASH_LABEL: expected_hash or build_hash(image),
    }
    if docker_platform:
        _require_platform_support(image, docker_platform)
        print(
            f"Building Docker image {image} from {dockerfile.name} "
            f"(platform={docker_platform})..."
        )
    else:
        print(f"Building Docker image {image} from {dockerfile.name}...")

    if image in NIKA_IMAGE_BUILDKIT:
        cmd = [
            "docker",
            "build",
            "-f",
            dockerfile.name,
            "-t",
            image,
            "--network=host",
            *(f"--build-arg={key}={value}" for key, value in _BUILD_ARGS.items()),
            *(f"--label={key}={value}" for key, value in labels.items()),
            ".",
        ]
        if docker_platform:
            cmd[2:2] = ["--platform", docker_platform]
        env = {**os.environ, "DOCKER_BUILDKIT": "1"}
        try:
            subprocess.run(
                cmd,
                cwd=str(dockerfile.parent),
                env=env,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"Failed to build Docker image {image}") from exc
    else:
        build_kwargs: dict = {
            "path": str(dockerfile.parent),
            "dockerfile": dockerfile.name,
            "tag": image,
            "network_mode": "host",
            "rm": True,
            "buildargs": _BUILD_ARGS,
            "labels": labels,
        }
        if docker_platform:
            build_kwargs["platform"] = docker_platform

        try:
            _, build_log = docker_client().images.build(**build_kwargs)
            for chunk in build_log:
                if "stream" in chunk:
                    print(chunk["stream"], end="")
                elif "error" in chunk:
                    raise BuildError(chunk["error"], build_log)
        except BuildError as exc:
            raise RuntimeError(f"Failed to build Docker image {image}") from exc

    if docker_platform:
        _assert_image_architecture(image, _arch_from_platform(docker_platform))


def pull_image(image: str, *, platform: str | None = None) -> None:
    from docker.errors import APIError

    if image == SONIC_IMAGE:
        pull_image(SONIC_SOURCE_IMAGE, platform=platform or "linux/amd64")
        repo, tag = _split_image_tag(image)
        if (
            not docker_client()
            .images.get(docker_image_ref(SONIC_SOURCE_IMAGE))
            .tag(repo, tag=tag)
        ):
            raise RuntimeError(
                f"Failed to tag Docker image {SONIC_SOURCE_IMAGE} as {image}"
            )
        return

    docker_platform = platform if platform is not None else _platform_for_image(image)
    if docker_platform:
        _require_platform_support(image, docker_platform)
        print(f"Pulling Docker image {image} (platform={docker_platform})...")
    else:
        print(f"Pulling Docker image {image}...")
    try:
        if docker_platform:
            docker_client().images.pull(
                docker_image_ref(image), platform=docker_platform
            )
        else:
            docker_client().images.pull(docker_image_ref(image))
    except APIError as exc:
        raise RuntimeError(f"Failed to pull Docker image {image}") from exc

    if docker_platform:
        _assert_image_architecture(image, _arch_from_platform(docker_platform))


def _tag_pinned_image(image: str) -> None:
    """Point the tag of a digest-pinned image (``repo:tag@sha256:…``) at it.

    A pull by digest leaves the image untagged, but Kathara reads a machine's
    image tag, so ``kathara/p4:latest`` must name the pinned version.
    """
    name = image.split("@", 1)[0]
    if ":" not in name.rsplit("/", 1)[-1]:
        return
    pinned_id = _local_image_id(image)
    if pinned_id is None or _local_image_id(name) == pinned_id:
        return
    repo, tag = _split_image_tag(name)
    print(f"Tagging Docker image {image} as {name}...")
    if not docker_client().images.get(docker_image_ref(image)).tag(repo, tag=tag):
        raise RuntimeError(f"Failed to tag Docker image {image} as {name}")


def _ensure_built(image: str, *, force_rebuild: bool, ensured: set[str]) -> None:
    if image in ensured:
        return
    ensured.add(image)
    for parent in dockerfile_parents(image):
        if _is_locally_buildable(parent):
            _ensure_built(parent, force_rebuild=force_rebuild, ensured=ensured)
        elif "@sha256:" not in parent and not image_exists(parent):
            pull_image(parent)

    if not force_rebuild and image_build_hash(image) == build_hash(image):
        return

    # Cold starts can overlap. The preceding worker may have built the tag
    # while we waited. Hold just one image lock at a time.
    repo, tag = _split_image_tag(image)
    filename = f"{repo.replace('/', '_')}:{tag or 'latest'}.lock"
    # Separate checkouts can share Docker. Engine containers can share state
    # while having private /tmp directories. Always acquire in this order.
    host = owned_runtime_dir(_IMAGE_LOCK_DIR, create=True)
    if host is None:
        raise RuntimeError("Docker image lock directory disappeared")
    with (
        host_file_lock(host / filename),
        host_file_lock(cache_dir() / "image-locks" / filename),
    ):
        expected = build_hash(image)
        if force_rebuild:
            reason = "force rebuild"
        elif not image_exists(image):
            if _reuse_build(image, expected):
                return
            reason = "missing"
        elif image_build_hash(image) != expected:
            reason = "outdated"
        else:
            return
        print(f"Docker image {image}: {reason}")
        build_nika_image(image, expected_hash=expected)


def ensure_nika_docker_images(
    required_images: Iterable[str], *, force_rebuild: bool = False
) -> None:
    """Ensure required images are available locally and current.

    Locally buildable ``nika/*`` images are built when missing or when their
    build-hash label does not match the current Dockerfile, sources, and
    parent images. A missing image is first recovered by retagging an
    identical build from another tag in the same repository. Parent images are ensured before their children.
    Other images (e.g. upstream ``kathara/p4``) are pulled when missing. With
    ``force_rebuild=True``, every buildable image is rebuilt.

    Images listed in ``NIKA_IMAGE_PLATFORMS`` are built/pulled for that
    platform. ``nika/onos`` builds for the host architecture. A digest-pinned
    image's tag (e.g. ``kathara/p4:latest``) is pointed at the pinned version.
    """
    required = {img for img in required_images if img}
    if not required:
        return

    buildable = {img for img in required if _is_locally_buildable(img)}
    pullable = required - buildable

    ensured: set[str] = set()
    for image in sorted(buildable):
        _ensure_built(image, force_rebuild=force_rebuild, ensured=ensured)

    to_pull = {img for img in pullable if not image_exists(img)}
    if to_pull:
        print(f"Missing Docker images (pull): {', '.join(sorted(to_pull))}")
        for image in sorted(to_pull):
            pull_image(image)

    still_missing = {img for img in required if not image_exists(img)}
    if still_missing:
        raise RuntimeError(
            "Failed to ensure required Docker images: "
            + ", ".join(sorted(still_missing))
        )
    for image in sorted(pullable):
        if "@sha256:" in image:
            _tag_pinned_image(image)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Build NIKA Docker images.")
    parser.add_argument(
        "-f",
        "--force-rebuild",
        action="store_true",
        help="Rebuild images even if they already exist locally.",
    )
    parser.add_argument(
        "images",
        nargs="*",
        metavar="IMAGE",
        help="Images to build (default: all known nika/* images).",
    )
    args = parser.parse_args()
    required = args.images or list(all_image_dockerfiles().keys())
    ensure_nika_docker_images(required, force_rebuild=args.force_rebuild)


if __name__ == "__main__":
    main()
