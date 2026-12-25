"""Install-time preparation and reconciliation of NIKA images and caches."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from docker.errors import APIError

from nika.config import cache_dir
from nika.net_env.net_env_pool import all_image_dockerfiles
from nika.net_env.utils.kathara.docker_files.docker_images import (
    IMAGE_LABEL,
    docker_image_ref,
    dockerfile_parents,
    ensure_nika_docker_images,
    host_machine_arch,
    image_repository,
)
from nika.runtime.shared.containers import docker_client

VRNETLAB_BASE_IMAGE = "ghcr.io/srl-labs/vrnetlab-base:0.3.0@sha256:57f36ae1cf44a78a6b2cad35a6276565c56edfd28e8160ae9a772929db28fd6d"

# Shared general-purpose base repositories that users may also use outside NIKA;
# stale tags in these repositories are never pruned automatically.
_SHARED_UPSTREAM_REPOS = frozenset(
    {
        "alpine",
        "debian",
        "ubuntu",
        "python",
        "postgres",
        "golang",
        "rust",
        "nginx",
        "eclipse-temurin",
        "quay.io/frrouting/frr",
    }
)
_SHARED_UPSTREAM_PREFIXES = (
    "kathara/",
    "nika/",
    "prom/",
    "rancher/mirrored-",
    "rancher/local-path-provisioner",
    "registry.k8s.io/",
)


def _strip_digest(ref: str) -> str:
    return ref.split("@", 1)[0]


def _tag_ref(ref: str) -> str:
    name = _strip_digest(ref)
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _owned_repo_rules() -> tuple[frozenset[str], tuple[str, ...]]:
    """Derive NIKA-only repositories and prefixes from platforms, Dockerfiles, and scenarios."""
    from nika.net_env.net_env_pool import list_all_net_envs, load_net_env_class
    from nika.platforms import all_platforms

    repos: set[str] = {"batfish/batfish"}
    for platform in all_platforms():
        if platform.image:
            repos.add(image_repository(platform.image))
    for parent in build_parent_images():
        repo = image_repository(parent)
        if repo not in _SHARED_UPSTREAM_REPOS and not repo.startswith(
            _SHARED_UPSTREAM_PREFIXES
        ):
            repos.add(repo)
    prefixes: set[str] = set()
    seen_classes: set[type] = set()
    for scenario in list_all_net_envs(backend="kathara"):
        cls = load_net_env_class(scenario, backend="kathara")
        if cls in seen_classes:
            continue
        seen_classes.add(cls)
        prefixes.update(cls.OWNED_IMAGE_REPO_PREFIXES)
    return frozenset(repos), tuple(sorted(prefixes))


def _is_nika_only_repo(
    repository: str,
    repos: frozenset[str] | None = None,
    prefixes: tuple[str, ...] | None = None,
) -> bool:
    if repos is None or prefixes is None:
        repos, prefixes = _owned_repo_rules()
    return repository in repos or repository.startswith(prefixes)


def _k8s_workload_images() -> list[str]:
    from nika.net_env.net_env_pool import list_all_net_envs
    from nika.net_env.utils.k8s_workload_cache import workload_images_for_scenario

    return sorted(
        {
            image
            for scenario, spec in list_all_net_envs().items()
            if spec.k8s_image_cache
            for image in workload_images_for_scenario(scenario)
        }
    )


def runtime_images() -> list[str]:
    """Docker images any non-vendor scenario, failure, or k8s lab deploys."""
    from nika.net_env.net_env_pool import list_all_net_envs, load_net_env_class
    from nika.net_env.utils.containerlab.base import LINUX_IMAGE
    from nika.net_env.utils.nokia_srlinux.common import SRL_IMAGE
    from nika.release.catalog import collect_images_for_scenarios

    images: set[str] = set()
    inspect = set()
    for name, spec in list_all_net_envs(backend="kathara").items():
        if spec.licensed_images:
            continue
        cls = load_net_env_class(name, backend="kathara")
        if cls.DEFAULT_HOST_IMAGES:
            images.update(cls.DEFAULT_HOST_IMAGES)
        else:
            inspect.add(name)
    images.update(collect_images_for_scenarios(inspect))
    images.update({SRL_IMAGE, LINUX_IMAGE})
    # Include local images used by failure injectors and runtime helpers.
    images.update(all_image_dockerfiles())
    return sorted(images)


def build_parent_images() -> list[str]:
    """External ``FROM`` images pulled to build local nika/* images."""
    local_images = all_image_dockerfiles()
    return sorted(
        {
            parent
            for image in local_images
            for parent in dockerfile_parents(image)
            if parent not in local_images
        }
    )


def owned_images(runtime: Iterable[str]) -> list[str]:
    """Every Docker image the current NIKA release may create or pull."""
    from nika.net_env.utils.iosxr.common import IMAGE as XRD_IMAGE
    from nika.net_env.utils.routeros.common import IMAGE as ROUTEROS_IMAGE
    from nika.net_env.utils.sonic.common import IMAGE as SONIC_IMAGE
    from nika.net_env.utils.sonic.common import SOURCE_IMAGE as SONIC_SOURCE_IMAGE
    from nika.validation.batfish.service import BATFISH_IMAGE

    images = set(runtime)
    images.update(build_parent_images())
    images.update(
        {
            ROUTEROS_IMAGE,
            f"{ROUTEROS_IMAGE}-{host_machine_arch()}",
            XRD_IMAGE,
            SONIC_IMAGE,
            SONIC_SOURCE_IMAGE,
            VRNETLAB_BASE_IMAGE,
            BATFISH_IMAGE,
        }
    )
    return sorted(images)


def _prune_stale_images(owned: list[str]) -> list[str]:
    """Remove superseded NIKA image tags and dangling NIKA builds.

    Keep all tagged nika/* builds, including pinned engines. Prune only
    dedicated dependency repositories and dangling images
    labeled by a NIKA build. Images used by any container are kept.
    """
    client = docker_client()
    owned_repos, owned_prefixes = _owned_repo_rules()
    keep_tags = {_tag_ref(ref) for ref in owned}
    keep_digests = {docker_image_ref(ref) for ref in owned if "@" in ref}
    in_use = {
        container.attrs.get("Image")
        for container in client.containers.list(all=True, ignore_removed=True)
    }
    actions: list[str] = []

    def remove(ref: str, image_id: str) -> None:
        if image_id in in_use:
            actions.append(f"kept {ref} (used by a container)")
            return
        try:
            client.images.remove(ref)
        except APIError as exc:
            actions.append(f"kept {ref} ({exc.explanation or exc})")
            return
        actions.append(f"removed stale image {ref}")

    for image in client.images.list():
        # Docker 29 can also list digest references in RepoTags. Removing one
        # can drop the pinned image along with its current tag.
        tags = []
        digests = set(image.attrs.get("RepoDigests") or [])
        for ref in image.tags:
            if "@" in ref:
                digests.add(docker_image_ref(ref))
            else:
                tags.append(ref)
        kept = bool(set(tags) & keep_tags or digests & keep_digests)
        stale = [
            tag
            for tag in tags
            if tag not in keep_tags
            and _is_nika_only_repo(image_repository(tag), owned_repos, owned_prefixes)
        ]
        if not tags and not kept and digests:
            if all(
                _is_nika_only_repo(image_repository(ref), owned_repos, owned_prefixes)
                for ref in digests
            ):
                remove(sorted(digests)[0], image.id)
            continue
        remaining = len(tags)
        for tag in stale:
            # Untagging the last tag of a kept image would delete it.
            if kept and remaining <= 1:
                continue
            remove(tag, image.id)
            remaining -= 1

    for image in client.images.list(filters={"dangling": True, "label": IMAGE_LABEL}):
        remove(image.id, image.id)
    return actions


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def prune_stale_caches() -> list[str]:
    """Remove ``.nika_cache`` entries the current release no longer uses."""
    from nika.net_env.net_env_pool import list_all_net_envs, load_net_env_class
    from nika.net_env.utils.k8s_workload_cache import cache_root, cache_tar_path
    from nika.net_env.utils.routeros.common import IMAGE as ROUTEROS_IMAGE

    actions: list[str] = []

    def prune(directory: Path, keep: set[str], label: str) -> None:
        if not directory.is_dir():
            return
        for entry in sorted(directory.iterdir()):
            if entry.name not in keep:
                _remove_path(entry)
                actions.append(f"removed stale {label} {entry.name}")

    prune(
        cache_root(),
        {cache_tar_path(image).name for image in _k8s_workload_images()},
        "k8s image archive",
    )
    downloads: dict[str, set[str]] = {}
    for scenario in list_all_net_envs(backend="kathara"):
        cls = load_net_env_class(scenario, backend="kathara")
        for directory, names in cls.cached_downloads().items():
            downloads.setdefault(directory, set()).update(names)
    for directory, names in sorted(downloads.items()):
        prune(cache_dir() / directory, names, f"{directory} download")

    routeros_version = ROUTEROS_IMAGE.rsplit(":", 1)[1]
    vendor = Path(os.environ.get("NIKA_VENDOR_CACHE") or cache_dir() / "vendor")
    if vendor.is_dir():
        for entry in sorted(vendor.glob("chr-*")):
            current = entry.name.startswith(
                (f"chr-{routeros_version}.", f"chr-{routeros_version}-")
            )
            if not current or entry.name.endswith(".partial"):
                _remove_path(entry)
                actions.append(f"removed stale vendor download {entry.name}")
    return actions


def prepare_all_images(
    *,
    force_rebuild: bool = False,
    scenarios: Iterable[str] | None = None,
) -> None:
    """Reconcile, then build, pull, and cache everything benchmarks deploy.

    When *scenarios* is provided, prepare only the images and workload caches
    needed by those scenarios while still running stale-cache and stale-image
    reconciliation against the full release inventory.
    """
    from nika.agents.sandbox.backend import prepare_configured_sandbox_templates
    from nika.net_env.net_env_pool import list_all_net_envs
    from nika.net_env.utils.k8s_workload_cache import cache_scenario
    from nika.net_env.utils.sonic.common import ensure_sonic_image
    from nika.release.catalog import collect_images_for_scenarios

    # Images are pruned only after ensure: it retags identical builds from
    # other NIKA versions (e.g. nika/base:latest) instead of rebuilding them.
    for action in prune_stale_caches():
        print(action)
    all_envs = list_all_net_envs()
    full_runtime = runtime_images()
    if scenarios is None:
        ensure_nika_docker_images(full_runtime, force_rebuild=force_rebuild)
        ensure_sonic_image()
        for scenario, spec in sorted(all_envs.items()):
            if spec.k8s_image_cache:
                cache_scenario(scenario)
    else:
        selected = {name.strip() for name in scenarios if name.strip()}
        unknown = sorted(selected - set(all_envs))
        if unknown:
            raise ValueError(f"Unknown scenario(s) for image preparation: {unknown}")
        scoped = collect_images_for_scenarios(selected)
        ensure_nika_docker_images(scoped, force_rebuild=force_rebuild)
        for scenario in sorted(selected):
            if all_envs[scenario].k8s_image_cache:
                cache_scenario(scenario)
    images = prepare_configured_sandbox_templates()
    ensure_nika_docker_images(images)
    actions = _prune_stale_images(owned_images(full_runtime))
    for action in actions:
        print(action)
    if not actions:
        print("No stale NIKA images")
