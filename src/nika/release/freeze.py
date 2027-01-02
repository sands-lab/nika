"""Immutable benchmark release freezing and atomic staging."""

from __future__ import annotations

import errno
import hashlib
import os
import tempfile
import warnings
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from nika.engine_protocol import API_VERSION
from nika.net_env.utils.kathara.docker_files.docker_images import docker_image_ref
from nika.release.admission_receipt import AdmissionReceipt, validate_receipt
from nika.release.catalog import (
    BENCHMARK_ID,
    DEFAULTS_V1,
    RELEASE_MANIFEST_FILE,
    RESOURCES_V1,
    SCORING,
    BenchmarkRelease,
    ReleaseError,
    _benchmark_failures,
    _check_contract_versions,
    _mapping,
    _normalize_split_meta,
    _tools_for_cases,
    _validate_release_splits,
    _validate_version,
    collect_images_for_cases,
    collect_images_for_scenarios,
    list_releases,
    load_release,
    load_release_from_dir,
    read_git_commit,
    releases_dir,
    verify_local_release_tasks,
)
from nika.release.load_config import (
    load_benchmark_yaml,
    read_benchmark_document,
    snapshot_benchmark_document,
)
from nika.release.materialize import materialize_cases, write_cases_yaml
from nika.release.provenance import SCHEMA_VERSION


def write_release_manifest(
    dest: Path,
    *,
    version: str,
    splits: dict[str, Any],
    defaults: dict[str, Any],
    scoring: dict[str, Any],
    tools: dict[str, Any],
    resources: dict[str, Any],
    images: dict[str, Any],
    engine: dict[str, Any] | None = None,
    revision_of: str | None = None,
) -> None:
    normalized_splits = {
        name: _normalize_split_meta(meta, name=name) for name, meta in splits.items()
    }
    manifest: dict[str, Any] = {
        "id": BENCHMARK_ID,
        "version": version,
    }
    if revision_of is not None:
        manifest["revision_of"] = revision_of
    manifest.update(
        {
            "schema_version": SCHEMA_VERSION,
            "splits": normalized_splits,
            "default_split_for_release": "test" if "test" in splits else "dev",
            "defaults": defaults,
            "scoring": scoring,
            "tools": tools,
            "images": images,
        }
    )
    if engine is not None:
        manifest["engine"] = {
            "api": {"version": API_VERSION},
            **_mapping(engine, "engine"),
        }
        _check_contract_versions(manifest, name=version)
    if resources:
        manifest["resources"] = resources
    (dest / RELEASE_MANIFEST_FILE).write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _publish_release(staging: Path, dest: Path) -> None:
    """Use Linux RENAME_NOREPLACE to protect even a racing empty directory."""
    import ctypes

    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is not None:
        at_fdcwd, no_replace = -100, 1
        if (
            rename(
                at_fdcwd, os.fsencode(staging), at_fdcwd, os.fsencode(dest), no_replace
            )
            == 0
        ):
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise OSError(error, os.strerror(error), dest)
    if dest.exists(follow_symlinks=False):
        raise FileExistsError(dest)
    staging.rename(dest)


@contextmanager
def _stage_release(dest: Path, *, mode: int) -> Iterator[Path]:
    """Publish only a complete release and never clean up another writer's files."""
    if dest.exists(follow_symlinks=False):
        raise ReleaseError(f"Release destination already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Keep RELEASE.yaml below the version discovery level until publication.
    with tempfile.TemporaryDirectory(prefix=".nika-freeze-", dir=dest.parent) as work:
        staging = Path(work) / "release"
        staging.mkdir(mode=mode)
        yield staging
        try:
            _publish_release(staging, dest)
        except FileExistsError as exc:
            raise ReleaseError(f"Release destination already exists: {dest}") from exc


def _freeze_manifest(
    staging: Path,
    version: str,
    rows: dict[str, list[dict[str, Any]]],
    images: list[str],
    engine: dict[str, Any] | None,
    *,
    revision_of: str | None = None,
) -> None:
    cases = [row for split in rows.values() for row in split]
    write_release_manifest(
        staging,
        version=version,
        splits={
            name: {
                "case_count": len(split),
                "sha256": hashlib.sha256(
                    (staging / f"{name}.yaml").read_bytes()
                ).hexdigest(),
            }
            for name, split in rows.items()
        },
        engine=engine,
        defaults=DEFAULTS_V1,
        scoring=SCORING,
        tools=_tools_for_cases(cases),
        resources=RESOURCES_V1,
        images={"required": images},
        revision_of=revision_of,
    )


def _candidate_revision_of(source_dir: Path) -> str | None:
    """Return the validated base release version if both splits declare ``revision_of``."""
    declared: dict[str, str | None] = {}
    for name in ("dev.yaml", "test.yaml"):
        path = source_dir / name
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ReleaseError(
                f"Invalid candidate split YAML (expected mapping): {path}"
            )
        value = raw.get("revision_of")
        if value is None:
            declared[name] = None
            continue
        if not isinstance(value, str) or not value.strip():
            raise ReleaseError(
                f"{name}: 'revision_of' must be a non-empty release version string, "
                f"got {value!r}"
            )
        declared[name] = value.strip()
    dev_rev, test_rev = declared["dev.yaml"], declared["test.yaml"]
    if dev_rev != test_rev:
        raise ReleaseError(
            f"Candidate splits disagree on revision_of: "
            f"dev.yaml={dev_rev!r}, test.yaml={test_rev!r}"
        )
    if dev_rev is None:
        return None
    available = list_releases()
    if dev_rev not in available:
        raise ReleaseError(
            f"Unknown revision_of base release {dev_rev!r}; "
            f"available: {', '.join(available) or '(none)'}"
        )
    return dev_rev


def _release_failures(version: str) -> set[str]:
    """Return the non-healthy failure set covered by an existing frozen release.

    Legacy failure aliases in a published release resolve to their current
    canonical names through the failure registry.
    """
    from nika.failures.registry import resolve_failure_name
    from nika.incident import is_healthy_case, row_failures

    dev_cases = load_release(version, split="dev", read_tasks=True).cases
    test_cases = load_release(version, split="test", read_tasks=True).cases
    return {
        resolve_failure_name(failure)
        for row in dev_cases + test_cases
        for failure in row_failures(row)
        if not is_healthy_case(failure)
    }


def validate_candidate_splits(
    source_dir: Path,
    *,
    version: str,
    dev: list[dict[str, Any]] | None = None,
    test: list[dict[str, Any]] | None = None,
) -> str | None:
    """Validate candidate ``dev.yaml`` and ``test.yaml`` splits, honoring ``revision_of``."""
    source_dir = Path(source_dir)
    revision_of = _candidate_revision_of(source_dir)
    dev_rows = (
        load_benchmark_yaml(source_dir / "dev.yaml", release=version)
        if dev is None
        else dev
    )
    test_rows = (
        load_benchmark_yaml(source_dir / "test.yaml", release=version)
        if test is None
        else test
    )
    if revision_of is not None:
        expected_failures = _release_failures(revision_of)
        require_unseen_networks = False
    else:
        expected_failures = _benchmark_failures()
        require_unseen_networks = True
    _validate_release_splits(
        dev_rows,
        test_rows,
        expected_failures=expected_failures,
        require_unseen_networks=require_unseen_networks,
    )
    return revision_of


def freeze_release(
    *,
    version: str,
    source_cases: Path,
    out_dir: Path | None = None,
    engine: dict[str, Any] | None = None,
) -> BenchmarkRelease:
    """Create a minimal single-split (dev) release for tests / local experiments."""
    _validate_version(version)
    raw = read_benchmark_document(source_cases)
    cases = materialize_cases(raw["cases"])
    dest = out_dir or (releases_dir() / version)
    with _stage_release(dest, mode=0o777) as staging:
        path = staging / "dev.yaml"
        write_cases_yaml(path, seed=raw.get("seed"), cases=cases)
        loaded = load_benchmark_yaml(path, release=version)
        images = collect_images_for_scenarios({row["scenario"] for row in loaded})
        _freeze_manifest(staging, version, {"dev": loaded}, images, engine)
        release = load_release_from_dir(staging)
    return replace(release, root=dest, cases_path=dest / "dev.yaml")


def freeze_split_release(
    *,
    version: str,
    source_dir: Path,
    out_dir: Path | None = None,
    engine: dict[str, Any] | None = None,
    admission_path: Path | None = None,
    image_ids: Mapping[str, str] | None = None,
) -> BenchmarkRelease:
    """Freeze validated Dev/Test candidate files as an immutable release."""
    _validate_version(version)
    source_dir = Path(source_dir)
    required = ("dev.yaml", "test.yaml")
    missing = [name for name in required if not (source_dir / name).is_file()]
    if missing:
        raise ReleaseError(f"Release candidate is missing files: {missing}")
    git_state = read_git_commit()
    dest = out_dir or (releases_dir() / version)
    with _stage_release(dest, mode=0o700) as staging:
        for name in required:
            (staging / name).write_bytes(
                snapshot_benchmark_document(source_dir / name, release=version)
            )

        # Validate exactly the bytes we publish, independent of the candidate tree.
        dev = load_benchmark_yaml(staging / "dev.yaml", release=version)
        test = load_benchmark_yaml(staging / "test.yaml", release=version)
        revision_of = validate_candidate_splits(
            staging, version=version, dev=dev, test=test
        )

        import docker
        from docker.errors import DockerException

        receipt_path = admission_path or source_dir / "admission.json"
        try:
            raw_receipt = receipt_path.read_bytes()
            receipt = AdmissionReceipt.model_validate_json(raw_receipt)
            rows = dev + test
            required_images = collect_images_for_cases(rows)
            if image_ids is None:
                from nika.net_env.utils.kathara.docker_files.docker_images import (
                    canonical_image_digest,
                )

                with closing(docker.from_env()) as client:
                    resolved_image_ids = {
                        ref: canonical_image_digest(client.images.get(ref))
                        for ref in map(docker_image_ref, required_images)
                    }
            else:
                missing_refs = [
                    ref
                    for ref in map(docker_image_ref, required_images)
                    if ref not in image_ids
                ]
                if missing_refs:
                    raise ValueError(
                        f"Missing required image digest(s): {missing_refs}"
                    )
                resolved_image_ids = {
                    ref: str(image_ids[ref])
                    for ref in map(docker_image_ref, required_images)
                }
            validate_receipt(receipt, rows, git_state, resolved_image_ids)
        except (OSError, ValueError, DockerException) as exc:
            raise ReleaseError(f"Invalid admission receipt: {exc}") from exc
        (staging / "admission.json").write_bytes(raw_receipt)

        if engine is None:
            warnings.warn(
                "Freezing an in-process release. Specify engine.tag or engine.image "
                "to pin the engine for publication.",
                UserWarning,
                stacklevel=2,
            )
        _freeze_manifest(
            staging,
            version,
            {"dev": dev, "test": test},
            required_images,
            engine,
            revision_of=revision_of,
        )
        release = load_release_from_dir(staging)
        verify_local_release_tasks(release)
        verify_local_release_tasks(load_release_from_dir(staging, split="test"))
    return replace(release, root=dest, cases_path=dest / "dev.yaml")
