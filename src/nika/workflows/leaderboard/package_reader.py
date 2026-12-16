"""Validate the shared layout and public identity before processing trial files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import ValidationError

from nika.workflows.leaderboard.issues import (
    IssueCollector,
    ValidationIssue,
    ValidationReport,
)
from nika.workflows.leaderboard.meta_input import MetaInputError, parse_public_metadata
from nika.workflows.leaderboard.schema import (
    IDENTITY_FILENAME,
    METADATA_FILENAME,
    METRICS_FILENAME,
    RCA_CONFUSION_FILENAME,
    README_FILENAME,
    RESULTS_DIRNAME,
    TRIALS_DIRNAME,
    PackageIdentity,
    resolve_repo_path,
)
from nika.workflows.leaderboard.secrets import reject_package_symlinks


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_identity(path: Path) -> PackageIdentity:
    raw = path.read_bytes()
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - SafeLoader may raise from tag constructors
        # PyYAML tag constructors also raise built-in errors containing input.
        raise ValueError("expected UTF-8 YAML") from None
    return PackageIdentity.model_validate(data)


def failed(code: str, item: str) -> ValidationReport:
    return ValidationReport(issues=[ValidationIssue(code, items=[item])])


def read_package_identity(
    root: Path,
    kind: Literal["submission", "trajectories"],
    *,
    paired_scores: str | Path | None = None,
) -> PackageIdentity | ValidationReport:
    """Return the identity or a blocking report before reading any trial."""
    if not root.is_dir():
        return failed("ERROR_PACKAGE_INCOMPLETE", f"{kind} dir not found: {root}")
    try:
        reject_package_symlinks(root)
        if paired_scores is not None:
            reject_package_symlinks(resolve_repo_path(paired_scores))
    except ValueError as exc:
        return failed("ERROR_PACKAGE_INCOMPLETE", str(exc))

    base = root / RESULTS_DIRNAME if kind == "submission" else root
    identity_path = base / IDENTITY_FILENAME
    required = [root / METADATA_FILENAME, root / README_FILENAME, identity_path]
    if kind == "submission":
        required.extend([base / METRICS_FILENAME, base / RCA_CONFUSION_FILENAME])
    issues = IssueCollector()
    for path in required:
        if not path.is_file():
            issues.add(
                "ERROR_PACKAGE_INCOMPLETE",
                f"missing file: {path.relative_to(root).as_posix()}",
            )
    trials = base / TRIALS_DIRNAME
    if not trials.is_dir():
        issues.add(
            "ERROR_PACKAGE_INCOMPLETE",
            f"missing directory: {trials.relative_to(root).as_posix()}/",
        )
    if issues.has_errors:
        return ValidationReport(issues=issues.issues)

    try:
        raw_meta = yaml.safe_load(
            (root / METADATA_FILENAME).read_text(encoding="utf-8")
        )
        if not isinstance(raw_meta, dict):
            raise MetaInputError(f"{METADATA_FILENAME} must be a YAML object")
        parse_public_metadata(raw_meta)
    except (MetaInputError, ValidationError, yaml.YAMLError) as exc:
        return failed("ERROR_METADATA_INVALID", f"invalid {METADATA_FILENAME}: {exc}")

    try:
        return load_identity(identity_path)
    except ValueError as exc:
        return failed(
            "ERROR_IDENTITY_INVALID",
            f"invalid {identity_path.relative_to(root).as_posix()}: {exc}",
        )
