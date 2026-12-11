"""Scan leaderboard package text for secrets and absolute paths."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml


def reject_package_symlinks(root: Path) -> None:
    """Reject symbolic links before opening untrusted package files."""
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(
                f"symbolic links are not allowed: {path.relative_to(root).as_posix()}"
            )


_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "openai_sk",
        re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "openai_proj",
        re.compile(r"\bsk-proj-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "anthropic_key",
        re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "api_key_assignment",
        # A masked or referenced value (``***``, ``<REDACTED>``, ``$OPENAI_API_KEY``)
        # is not a credential: harnesses print env vars that way. Text may be
        # JSON-escaped, so the value can end at a literal ``\n``.
        re.compile(
            r"(?i)\b(api[_-]?key|openai_api_key|anthropic_api_key|deepseek_api_key)\s*[=:]\s*"
            r"(?!(?:\\?[\"'])?(?:\*+|<redacted[^>\s]*>|\$\{?[A-Za-z_]\w*\}?)"
            r"(?:[\s\"',;]|\\[nrt\"]|$))\S+"
        ),
    ),
    (
        "bearer_token",
        # Prose about the scheme is not a credential. An Authorization header
        # still counts even when its value is one of these ordinary words.
        re.compile(
            r"(?i)\b(?:authorization\s*:\s*bearer\s+|"
            r"bearer\s+(?!(?:tokens?|authentication|scheme|headers?)(?![A-Za-z0-9\-._~+/=])))"
            r"[A-Za-z0-9\-._~+/]+=*"
        ),
    ),
    (
        "pem_private_key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ),
    (
        "hf_token",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    ),
)

# Host-local paths: user home trees and Windows drive paths. System paths such
# as /etc, /var and /tmp are lab-container state the agent inspects, not host
# leakage. Text may hold JSON-escaped strings, so a path may follow a literal
# ``\n``/``\r``/``\t`` escape, and ``x:\n`` (``Summary:\nBGP``) is not a drive.
# Past the drive, ``C:\\Users\\nina`` (escaped) stops only at a lone ``\``,
# and ``C:\Users\nina`` (raw) keeps every ``\`` that joins path characters.
# Each branch starts with a literal (``/`` or ``X:``) and checks what precedes
# it with a lookbehind, so the scan stays fast on large JSONL files.
PATH_START = r"/(?:(?<=\\[nrt]/)|(?<![\w.~-]/))"
_DRIVE = r"[A-Za-z]:(?:(?<=\\[nrt][A-Za-z]:)|(?<![\w\\][A-Za-z]:))"
_NOT_ESCAPE_AFTER = r"(?![nrt\s\"'\\]|u[0-9a-fA-F]{4})"
_PATH_CHAR = r"[^\s\"'\\]"
HOST_PATH_PATTERN = (
    rf"{PATH_START}(?:home|Users)/{_PATH_CHAR}*"
    rf"|{_DRIVE}(?:\\\\{_NOT_ESCAPE_AFTER}(?:{_PATH_CHAR}|\\\\)*"
    rf"|\\{_NOT_ESCAPE_AFTER}(?:{_PATH_CHAR}|\\(?={_PATH_CHAR}))*)"
)
_ABS_PATH_RE = re.compile(HOST_PATH_PATTERN)


def _walk_strings(value: Any, *, path: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        found.append((path or "$", value))
    elif isinstance(value, dict):
        for key, item in value.items():
            found.append((path or "$", str(key)))
            child = f"{path}.{key}" if path else str(key)
            found.extend(_walk_strings(item, path=child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = f"{path}[{index}]"
            found.extend(_walk_strings(item, path=child))
    return found


def scan_value_for_issues(value: Any, *, label: str) -> list[str]:
    """Return human-readable findings for secrets or absolute paths in *value*."""
    issues: list[str] = []
    for field_path, text in _walk_strings(value):
        if field_path.rsplit(".", 1)[-1].lower() == "authorization":
            text = f"Authorization: {text}"
        for name, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                issues.append(f"{label}:{field_path}: possible secret ({name})")
                break
        if _ABS_PATH_RE.search(text):
            # Allow URLs with http(s) that may look path-like in rare cases.
            if text.startswith(("http://", "https://")):
                continue
            issues.append(f"{label}:{field_path}: absolute path not allowed")
    return issues


def scan_package_dir(submission_dir: Path) -> list[str]:
    """Scan metadata/README/results JSON+YAML under a submission package."""
    from nika.workflows.leaderboard.schema import (
        IDENTITY_FILENAME,
        METADATA_FILENAME,
        METRICS_FILENAME,
        README_FILENAME,
        RESULTS_DIRNAME,
        TRIAL_RESULT_FILENAME,
        TRIALS_DIRNAME,
    )

    issues: list[str] = []
    targets = [
        submission_dir / METADATA_FILENAME,
        submission_dir / README_FILENAME,
        submission_dir / RESULTS_DIRNAME / IDENTITY_FILENAME,
        submission_dir / RESULTS_DIRNAME / METRICS_FILENAME,
    ]
    trials_root = submission_dir / RESULTS_DIRNAME / TRIALS_DIRNAME
    if trials_root.is_dir():
        targets.extend(sorted(trials_root.glob(f"*/{TRIAL_RESULT_FILENAME}")))

    for path in targets:
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8")
        rel = path.relative_to(submission_dir).as_posix()
        if path.name == README_FILENAME:
            issues.extend(scan_value_for_issues(raw, label=rel))
            continue
        if path.suffix in {".yaml", ".yml"}:
            data = yaml.safe_load(raw)
        else:
            data = json.loads(raw)
        issues.extend(scan_value_for_issues(data, label=rel))
    return issues


def scan_trajectory_package_dir(trajectories_dir: Path) -> list[str]:
    """Scan metadata/README/identity and per-trial trajectory text artifacts."""
    from nika.workflows.leaderboard.schema import (
        IDENTITY_FILENAME,
        METADATA_FILENAME,
        README_FILENAME,
        TRAJECTORY_OPTIONAL_SUCCESS_FILE,
        TRAJECTORY_REQUIRED_FILES,
        TRIALS_DIRNAME,
    )

    issues: list[str] = []
    targets = [
        trajectories_dir / METADATA_FILENAME,
        trajectories_dir / README_FILENAME,
        trajectories_dir / IDENTITY_FILENAME,
    ]
    trials_root = trajectories_dir / TRIALS_DIRNAME
    if trials_root.is_dir():
        for trial_dir in sorted(p for p in trials_root.iterdir() if p.is_dir()):
            for name in (*TRAJECTORY_REQUIRED_FILES, TRAJECTORY_OPTIONAL_SUCCESS_FILE):
                path = trial_dir / name
                if path.is_file():
                    targets.append(path)

    for path in targets:
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8")
        rel = path.relative_to(trajectories_dir).as_posix()
        if path.suffix in {".yaml", ".yml"}:
            data = yaml.safe_load(raw)
            issues.extend(scan_value_for_issues(data, label=rel))
            continue
        if path.suffix == ".json":
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                issues.extend(scan_value_for_issues(raw, label=rel))
            else:
                issues.extend(scan_value_for_issues(data, label=rel))
            continue
        if path.suffix == ".jsonl":
            # JSONL records end at "\n" only; splitlines() also breaks on
            # U+0085/U+2028 etc. that tool output can carry inside a string.
            lines = raw.split("\n")
            if lines and not lines[-1]:
                lines.pop()
            for line_number, line in enumerate(lines, start=1):
                label = f"{rel}:{line_number}"
                try:
                    data = json.loads(line)
                except json.JSONDecodeError as exc:
                    issues.append(f"{label}: invalid JSONL: {exc}")
                else:
                    issues.extend(scan_value_for_issues(data, label=label))
            continue
        # Plain text
        issues.extend(scan_value_for_issues(raw, label=rel))
    return issues
