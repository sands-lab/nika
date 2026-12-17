"""Run-record schema version and run provenance (contract D).

The run directory's ``run.json`` records the schema version of the records
this frontend wrote (``run.json``, ``nika.jsonl``, ``messages.jsonl``, and
``model_calls.jsonl``) and what produced the run: this frontend, the
benchmark engine and the engine API version they spoke, and the host that ran
the environments. The engine API version covers the files the engine writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nika.engine_protocol import (
    API_VERSION,
    EngineDescription,
    HostInfo,
    negotiate_api_version,
    require_supported,
)

# Run-record schema versions this frontend reads. Additive changes keep the
# version; a breaking change adds a new one here.
SCHEMA_VERSIONS: frozenset[int] = frozenset({1})
SCHEMA_VERSION = max(SCHEMA_VERSIONS)


class _Record(BaseModel):
    # A newer frontend may add fields within a results schema version.
    model_config = ConfigDict(extra="allow")


class FrontendProvenance(_Record):
    version: str | None = None
    commit: str | None = None
    dirty: bool | None = None


class EngineProvenance(_Record):
    """``tag`` and ``image`` are set when the release pins a benchmark engine.

    ``api`` is the engine API version the frontend and engine spoke.
    ``remote`` is the URL of the NIKA Remote lab host that ran a pinned
    engine; its ``image`` is an image on that host. ``firecracker`` marks
    an engine whose lab and session disappear with the trial VM.
    """

    release: str | None = None
    api: int
    tag: str | None = None
    commit: str | None = None
    dirty: bool | None = None
    image: str | None = None
    firecracker: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    remote: str | None = Field(default=None, exclude_if=lambda value: value is None)


class HostProvenance(_Record):
    docker: str | None = None
    kernel: str | None = None


class Provenance(_Record):
    frontend: FrontendProvenance
    engine: EngineProvenance
    host: HostProvenance | None = None


def engine_api_version(pin: Mapping[str, Any]) -> int:
    """Read a manifest's nested API pin or the scalar saved in provenance."""
    api = pin.get("api", API_VERSION)
    version: Any = api.get("version") if isinstance(api, Mapping) else api
    return negotiate_api_version([version])


def pinned_run_engine(run: dict[str, Any]) -> dict[str, Any] | None:
    """Return the run's pinned engine if its trials have one unambiguous scorer."""
    history = run.get("provenance_history", [])
    if not isinstance(history, list):
        raise ValueError("Invalid engine provenance history")
    if not history and "provenance" not in run:
        return None
    current = run.get("provenance")
    if not isinstance(current, dict):
        raise ValueError("Invalid engine provenance")
    images = set()
    for record in [*history, current]:
        engine = record.get("engine") if isinstance(record, dict) else None
        if not isinstance(engine, dict):
            raise ValueError("Invalid engine provenance")
        image = engine.get("image")
        if image is not None and not isinstance(image, str):
            raise ValueError("Invalid recorded engine image")
        if engine.get("tag") and not image:
            raise ValueError("Recorded pinned engine is missing its image identity")
        images.add(image)
    if len(images) != 1:
        raise ValueError(
            "Run provenance records different engine images; the trial's scorer is ambiguous"
        )
    return current["engine"] if current["engine"].get("image") else None


def check_schema_version(schema: object) -> None:
    """Check the schema of a saved run or packaged results."""
    require_supported("run-record schema", schema, SCHEMA_VERSIONS)


def _frontend_version() -> str | None:
    try:
        return version("nika")
    except PackageNotFoundError:
        return None


def _coerce_host_provenance(
    host: HostInfo | HostProvenance | Mapping[str, Any] | None,
) -> HostProvenance | None:
    if host is None:
        return None
    if isinstance(host, HostProvenance):
        return host
    if isinstance(host, HostInfo):
        return HostProvenance(**host.model_dump())
    return HostProvenance.model_validate(host)


def build_provenance(
    engine: EngineDescription | None,
    *,
    commit: str | None,
    dirty: bool,
    pinned: dict[str, Any] | None = None,
    host_facts: HostInfo | HostProvenance | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Provenance of a run launched by this frontend at *commit*.

    *engine* is what ``describe`` reported for a release run. Without it (an
    ad-hoc task batch), the current NIKA's engine ran the trials in process.
    *pinned* holds the ``tag`` and ``image`` of a benchmark engine container.
    *host_facts* supplies already-observed host facts (for example from
    ``nika.remote.host_info.engine_host_info`` when running against a remote
    daemon); otherwise provenance falls back to local host inspection.
    """
    if engine is None:
        engine_block = EngineProvenance(api=API_VERSION, commit=commit, dirty=dirty)
        if host_facts is not None:
            host: HostInfo | HostProvenance | Mapping[str, Any] | None = host_facts
        else:
            from nika.runtime.shared.host_info import local_host_info

            host = local_host_info()
    else:
        identity = dict(pinned or {})
        api = (
            engine_api_version(identity)
            if "api" in identity
            else negotiate_api_version(engine.api_versions)
        )
        require_supported("Engine API", api, frozenset(engine.api_versions))
        identity["api"] = api
        engine_block = EngineProvenance(
            release=engine.release_version,
            commit=engine.engine_commit,
            dirty=engine.engine_dirty,
            **identity,
        )
        host = host_facts if host_facts is not None else engine.host
    return Provenance(
        frontend=FrontendProvenance(
            version=_frontend_version(), commit=commit, dirty=dirty
        ),
        engine=engine_block,
        host=_coerce_host_provenance(host),
    ).model_dump(mode="json")


def run_results_fields(
    engine: EngineDescription | None,
    *,
    commit: str | None,
    dirty: bool,
    pinned: dict[str, Any] | None = None,
    host_facts: HostInfo | HostProvenance | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The contract D fields of a run directory's ``run.json``."""
    return {
        "schema_version": SCHEMA_VERSION,
        "provenance": build_provenance(
            engine,
            commit=commit,
            dirty=dirty,
            pinned=pinned,
            host_facts=host_facts,
        ),
    }


_RUN_IDENTITY_FIELDS = (
    "benchmark_id",
    "version",
    "split",
    "agent_type",
    "model",
    "llm_provider",
    "max_steps",
    "max_tokens",
    "n_trials",
    "case_timeout_sec",
    "official",
    "reasoning_effort",
    "sampling",
    "agent_timeout_sec",
    "access_role",
    "submission",
    "scoring",
    "schema_version",
)
# Older records acquire these fields on their first compatible resume.
_ADDITIVE_IDENTITY = (
    "policy_sha256",
    "tool_call_limits",
    "split_sha256",
    "task_grid_sha256",
    "fixed_model",
    "enable_skills",
    "submit_reject_limit",
)
_GIT_FIELDS = ("nika_git_commit", "nika_git_dirty")


def _check_resume(existing: dict[str, Any], proposed: dict[str, Any]) -> None:
    """Retain trials only if the execution and scoring contracts match."""
    history = existing.get("nika_git_history", [])
    if not isinstance(history, list) or not all(
        isinstance(item, dict) for item in history
    ):
        raise ValueError("Invalid nika_git_history. Expected a list of Git snapshots.")
    mismatches = [
        "Benchmark tasks changed. Use a new result directory."
        if key == "task_grid_sha256"
        else f"{key}: existing={existing.get(key)!r} requested={proposed.get(key)!r}"
        for key in (
            *_RUN_IDENTITY_FIELDS,
            *(k for k in _ADDITIVE_IDENTITY if k in existing),
        )
        if existing.get(key) != proposed.get(key)
    ]
    existing_engine = pinned_run_engine(existing) or {}
    requested_engine = pinned_run_engine(proposed) or {}
    if existing_engine.get("image") != requested_engine.get("image"):
        mismatches.append(
            "engine image: retained trials must keep their original scorer"
        )
    if mismatches:
        raise ValueError(
            "Existing run under this --result_dir does not match the "
            "requested configuration:\n  - "
            + "\n  - ".join(mismatches)
            + "\nUse a different --result_dir or align agent/model/n_trials/release."
        )

    changed = [
        key
        for key in (*_GIT_FIELDS, "provenance")
        if key in existing and key in proposed and existing[key] != proposed[key]
    ]
    if existing.get("nika_git_dirty") or proposed.get("nika_git_dirty"):
        if "nika_git_dirty" not in changed:
            changed.append("nika_git_dirty")
    if changed:
        print(
            "WARNING: resuming this run with changed or incomplete source/runtime provenance "
            f"({', '.join(changed)}). Completed trials are retained; new trials "
            "use the current launch. Review nika_git_history and provenance_history "
            "before comparing or publishing results."
        )


def merge_run_config(
    *, existing: dict[str, Any] | None, proposed: dict[str, Any]
) -> dict[str, Any]:
    """Preserve run identity and append only changes to source and runtime history."""
    for record in (existing, proposed):
        if record and "schema_version" in record:
            check_schema_version(record["schema_version"])
    if existing is not None:
        _check_resume(existing, proposed)

    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    out = dict(proposed, created_at=now) if existing is None else dict(existing)
    added = [key for key in _ADDITIVE_IDENTITY if key in proposed and key not in out]
    if added:
        # A new launch cannot attest to settings absent from earlier trials.
        since = out.get("identity_since", {})
        if not isinstance(since, dict):
            raise ValueError("Invalid identity_since. Expected a mapping.")
        out["identity_since"] = {**since, **dict.fromkeys(added, now)}
        out.update({key: proposed[key] for key in added})
        print(
            "WARNING: earlier trials have no recorded values for "
            f"{', '.join(added)}. Resume checks these settings from this launch."
        )
    out["updated_at"] = now
    previous = existing or {}

    def record_change(key: str, before: dict | None, current: dict) -> None:
        history = list(previous.get(key) or [])
        if not history and before:
            history.append({**before, "recorded_at": previous.get("created_at")})
        last = history[-1] if history else None
        if last is not None and key == "nika_git_history":
            last = {k: last.get(k) for k in _GIT_FIELDS}
        elif last is not None:
            last = {k: v for k, v in last.items() if k != "recorded_at"}
        if last != current:
            history.append({**current, "recorded_at": now})
        out[key] = history

    if any(k in proposed for k in _GIT_FIELDS):
        before = (
            {k: previous.get(k) for k in _GIT_FIELDS}
            if any(k in previous for k in _GIT_FIELDS)
            else None
        )
        record_change(
            "nika_git_history", before, {k: proposed.get(k) for k in _GIT_FIELDS}
        )
        out.update({k: proposed[k] for k in _GIT_FIELDS if k in proposed})
    if "provenance" in proposed:
        record_change(
            "provenance_history", previous.get("provenance"), proposed["provenance"]
        )
        out["provenance"] = proposed["provenance"]
    return out
