"""Git and container identities for reproducible admission checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nika.release.catalog import read_git_commit


class AdmissionProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    git_commit: str | None
    git_dirty: bool
    started_at: str
    completed_at: str | None = None
    session_id: str
    images: dict[str, dict[str, Any]] = Field(default_factory=dict)


def capture_provenance(session_id: str, runtime: Any) -> AdmissionProvenance:
    from nika.net_env.utils.kathara.docker_files.docker_images import (
        canonical_image_digest,
    )

    commit, dirty = read_git_commit()
    images: dict[str, dict[str, Any]] = {}
    for node in runtime.list_nodes():
        container = runtime.get_container(node)
        image = container.image
        images[node] = {
            "reference": container.attrs["Config"]["Image"],
            "image_id": canonical_image_digest(image),
            "repo_digests": image.attrs.get("RepoDigests") or [],
        }
    return AdmissionProvenance(
        git_commit=commit,
        git_dirty=dirty,
        started_at=datetime.now(UTC).isoformat(),
        session_id=session_id,
        images=images,
    )


def provenance_complete(provenance: AdmissionProvenance | None) -> bool:
    """Reject records without a finished, attributable live run."""
    return bool(
        provenance is not None
        and provenance.git_commit
        and provenance.completed_at
        and provenance.images
    )


def provenance_current(provenance: AdmissionProvenance | None) -> bool:
    """Accept completed evidence from the current clean commit."""
    commit, dirty = read_git_commit()
    return bool(
        provenance_complete(provenance)
        and provenance is not None
        and provenance.git_commit == commit
        and not provenance.git_dirty
        and not dirty
    )


def evidence_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def case_helper_images(row: dict[str, Any]) -> tuple[str, ...]:
    """Host helper images declared by ``row`` that are not persistent lab nodes."""
    from nika.failures.registry import get_failure_class
    from nika.incident import is_healthy_case, row_failures
    from nika.net_env.net_env_pool import list_all_net_envs
    from nika.net_env.utils.k8s_workload_cache import SKOPEO_IMAGE

    helpers: set[str] = set()
    spec = list_all_net_envs().get(str(row["scenario"]))
    if spec is not None and spec.k8s_image_cache:
        helpers.add(SKOPEO_IMAGE)
    for member in row_failures(row):
        if is_healthy_case(member):
            continue
        cls = get_failure_class(member)
        if cls is not None:
            helpers.update(getattr(cls, "REQUIRED_HOST_IMAGES", ()))
    return tuple(sorted(helpers))


def record_helper_images(
    provenance: AdmissionProvenance | None,
    helper_images: Iterable[str],
) -> None:
    """Attach local Docker digests of ephemeral helper images to ``provenance``."""
    refs = sorted(set(helper_images))
    if provenance is None or not refs:
        return
    from nika.net_env.utils.kathara.docker_files.docker_images import (
        canonical_image_digest,
        docker_image_ref,
    )
    from nika.runtime.shared.containers import docker_client

    try:
        client = docker_client()
    except Exception:  # noqa: BLE001 - unit tests may run without a Docker daemon
        return
    for raw_ref in refs:
        ref = docker_image_ref(raw_ref)
        try:
            image = client.images.get(ref)
        except Exception:  # noqa: BLE001 - missing helper surfaces in freeze validation
            continue
        provenance.images[f"helper:{ref}"] = {
            "reference": ref,
            "image_id": canonical_image_digest(image),
            "repo_digests": image.attrs.get("RepoDigests") or [],
        }


def record_image_ids(provenance: AdmissionProvenance, images: dict[str, str]) -> None:
    """Require each image reference to identify one build across all observations."""
    for node, info in provenance.images.items():
        digest = info.get("image_id") or ""
        reference = info.get("reference")
        if not reference or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Missing image provenance for node {node}")
        for ref in [reference, *info.get("repo_digests", ())]:
            if images.setdefault(ref, digest) != digest:
                raise ValueError(f"Inconsistent image ID for {ref}")
