"""Create a leaderboard submission package from a finished release run."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from nika.config import REPO_ROOT, resolve_results_root
from nika.engine_protocol import UnsupportedContractVersion
from nika.evaluator.validity import has_agent_trace
from nika.release.catalog import (
    BenchmarkRelease,
    load_run_record,
)
from nika.release.hf_remote import remote_trajectories_relpath
from nika.release.official import ReleaseReference, ReleaseSource
from nika.utils.errors import NikaLeaderboardError
from nika.utils.session_artifacts import ENGINE_RECORD_KEY, trace_seal_errors
from nika.workflows.benchmark.trials import (
    Trial,
    is_valid_trial,
    trial_dir,
)
from nika.workflows.leaderboard.aggregate import (
    build_rca_confusion,
)
from nika.workflows.leaderboard.contact import CONTACT_FILENAME, encrypt_contact
from nika.workflows.leaderboard.issues import IssueCollector, ValidationReport
from nika.workflows.leaderboard.meta_input import (
    MetaInputError,
    load_submission_dir,
    public_metadata,
    submission_slug,
)
from nika.workflows.leaderboard.pack_inputs import snapshot_trials, verify_snapshot
from nika.workflows.leaderboard.package_reader import load_identity
from nika.workflows.leaderboard.release_check import (
    aggregate_release_trials,
    check_trial_engine,
    compare_trial_ids,
    load_reference,
    release_drift_issue,
    run_commit_changes,
    submission_trials,
    trial_row,
)
from nika.workflows.leaderboard.schema import (
    IDENTITY_FILENAME,
    METADATA_FILENAME,
    METRICS_FILENAME,
    RCA_CONFUSION_FILENAME,
    README_FILENAME,
    RESULTS_DIRNAME,
    TRAJECTORIES_DIR_SUFFIX,
    TRAJECTORY_OPTIONAL_SUCCESS_FILE,
    TRAJECTORY_REQUIRED_FILES,
    TRIAL_RESULT_FILENAME,
    TRIALS_DIRNAME,
    BenchmarkIdentity,
    PackageIdentity,
    RunIdentity,
    SubmissionMetadata,
    TrialResult,
)
from nika.workflows.leaderboard.secrets import (
    HOST_PATH_PATTERN,
    PATH_START,
    scan_value_for_issues,
)
from nika.workflows.leaderboard.trial_results import (
    TrialResultError,
    read_json_object,
    trial_result_from_dir,
)


class LeaderboardPackError(NikaLeaderboardError, ValueError):
    """Invalid release-run inputs for packing a leaderboard submission."""


@dataclass(frozen=True)
class PackResult:
    """Scores package plus sibling trajectories package from one pack run."""

    scores_dir: Path
    trajectories_dir: Path


# run.json fields that hold paths on the host that recorded the trial.
_RECORDED_PATH_KEYS = ("session_dir", "runtime_workdir", "topology_file")
# A recorded path below one of these markers lies inside that host's checkout
# (or its runtime state dir); the part before the marker is the root to redact.
_CHECKOUT_MARKERS = ("/runtime/", "/src/nika/")
# The engine's own log names agent workspaces and labs under the checkout's
# runtime dir, e.g. ``<checkout>/runtime/agent_workspaces/<session>``.
_RUNTIME_PATH_RE = re.compile(
    r"(/[^\s\"'\\:,;=]+?)/runtime/(?:agent_workspaces|kathara|sessions|benchmark_runs)/"
)


def _recorded_host_roots(session_dir: Path) -> set[Path]:
    """Roots of the host that recorded a trial, read from its own records.

    A trial packed on another host (or copied from an archive) keeps that
    host's results directory and checkout in its trace, which the local roots
    in :func:`_host_path_redact` do not cover. ``run.json`` gives the results
    directory; the engine log ``nika.jsonl`` gives the checkout.
    """
    values: list[Any] = []
    try:
        data = json.loads((session_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        params = data.get("scenario_params")
        values += [data.get(key) for key in _RECORDED_PATH_KEYS]
        if isinstance(params, dict):
            values += [params.get(key) for key in _RECORDED_PATH_KEYS]
    try:
        with (session_dir / "nika.jsonl").open(encoding="utf-8") as log:
            values.extend(
                {
                    m.group(1) + "/runtime/"
                    for line in log
                    for m in _RUNTIME_PATH_RE.finditer(line)
                }
            )
    except OSError:
        pass
    roots: set[Path] = set()
    for value in values:
        if not isinstance(value, str) or not value.startswith("/"):
            continue
        for marker in _CHECKOUT_MARKERS:
            if marker in value:
                value = value.split(marker, 1)[0]
                break
        root = Path(value)
        # Keep at least two components so a root never covers all of /workspace.
        if len(root.parts) > 2:
            roots.add(root)
    return roots


def _host_path_redact(
    results_root: Path, recorded_roots: Iterable[Path] = ()
) -> re.Pattern[str]:
    """Match host-local paths: the validator's rule plus this host's roots.

    ``recorded_roots`` adds the roots a trial recorded on the host that ran it.
    """
    roots = {
        str(path)
        for root in (REPO_ROOT, resolve_results_root(), results_root)
        for path in (root, root.resolve())
        if path.parent != path
    }
    roots |= {str(root) for root in recorded_roots}
    # Roots are absolute, so each one starts with the "/" that PATH_START matches.
    local = "|".join(re.escape(r[1:]) for r in sorted(roots, key=len, reverse=True))
    checkout = rf"{PATH_START}(?:{local})(?![\w.-])[^\s\"'\\]*"
    return re.compile(rf"{checkout}|{HOST_PATH_PATTERN}")


# Agents can print private keys found on lab devices (e.g. a lab's TLS key).
# A JSONL record keeps the key's line breaks as literal ``\n`` escapes.
_PEM_KIND = r"(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY"
_PEM_BLOCK_REDACT = re.compile(
    rf"-----BEGIN ({_PEM_KIND})-----.*?-----END \1-----", re.DOTALL
)
# A key cut off before its END line: drop the base64 that follows BEGIN.
_PEM_HEAD_REDACT = re.compile(
    rf"-----BEGIN {_PEM_KIND}-----(?:\\[nr]|\s|[A-Za-z0-9+/=])*"
)


def _redact_text(text: str, path_re: re.Pattern[str]) -> str:
    text = _PEM_BLOCK_REDACT.sub("<REDACTED_PRIVATE_KEY>", text)
    text = _PEM_HEAD_REDACT.sub("<REDACTED_PRIVATE_KEY>", text)
    return path_re.sub("<REDACTED_PATH>", text)


# ``engine.environment`` keys a trial's packaged ``run.json`` keeps. An engine
# can add keys to that map, so a key is published only once it is listed here.
_PUBLISHED_ENVIRONMENT_KEYS = ("lab_name", "backend", "scenario_params", "metadata")
_PUBLISHED_ENVIRONMENT_METADATA_KEYS = (
    "topology_counts",
    "machine_identities",
    "telemetry",
)
# Host paths inside ``scenario_params``; the packaged record drops them.
_UNPUBLISHED_SCENARIO_PARAMS = ("topology_file", "runtime_workdir")


def _published_environment(environment: dict[str, Any]) -> dict[str, Any]:
    """The part of a trial's ``engine.environment`` a package publishes."""
    published = {
        key: environment[key]
        for key in _PUBLISHED_ENVIRONMENT_KEYS
        if key in environment
    }
    params = published.get("scenario_params")
    if isinstance(params, dict):
        published["scenario_params"] = {
            key: value
            for key, value in params.items()
            if key not in _UNPUBLISHED_SCENARIO_PARAMS
        }
    metadata = published.get("metadata")
    if isinstance(metadata, dict):
        published["metadata"] = {
            key: metadata[key]
            for key in _PUBLISHED_ENVIRONMENT_METADATA_KEYS
            if key in metadata
        }
    return published


def _published_run_record(data: dict[str, Any]) -> dict[str, Any]:
    engine = data.get(ENGINE_RECORD_KEY)
    if not isinstance(engine, dict) or not isinstance(engine.get("environment"), dict):
        return data
    return {
        **data,
        ENGINE_RECORD_KEY: {
            **engine,
            "environment": _published_environment(engine["environment"]),
        },
    }


def _sanitize_json_value(value: Any, path_re: re.Pattern[str]) -> Any:
    if isinstance(value, str):
        return _redact_text(value, path_re)
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v, path_re) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v, path_re) for v in value]
    return value


def _write_sanitized_trajectory_file(
    src: Path,
    dest: Path,
    *,
    trial_id: str,
    path_re: re.Pattern[str],
) -> None:
    if src.suffix == ".jsonl":
        with (
            src.open(encoding="utf-8") as records,
            dest.open("w", encoding="utf-8") as output,
        ):
            # Tool output may contain Unicode line separators inside a string.
            for line_number, line in enumerate(records, start=1):
                try:
                    data = json.loads(line.removesuffix("\n"))
                except json.JSONDecodeError as exc:
                    raise LeaderboardPackError(
                        f"{trial_id}/{src.name}:{line_number}: invalid JSONL: {exc}"
                    ) from exc
                output.write(
                    json.dumps(_sanitize_json_value(data, path_re), ensure_ascii=False)
                    + "\n"
                )
        return

    raw = src.read_text(encoding="utf-8")
    if src.suffix != ".json":
        dest.write_text(_redact_text(raw, path_re), encoding="utf-8")
        return
    data = json.loads(raw)
    if src.name == "run.json":
        if not isinstance(data, dict):
            raise LeaderboardPackError(f"Expected JSON object at {src}")
        data = _published_run_record(data)
        data["session_dir"] = trial_id
    _write_json(dest, _sanitize_json_value(data, path_re))


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _relative_result_hint(result_dir: Path) -> str:
    try:
        return result_dir.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return result_dir.name


def _write_json(path: Path, payload: Any) -> None:
    if hasattr(payload, "model_dump"):
        data = payload.model_dump(mode="json")
    else:
        data = payload
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_yaml(path: Path, payload: Any) -> None:
    if hasattr(payload, "model_dump"):
        data = payload.model_dump(mode="json", exclude_none=False)
    else:
        data = payload
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _resolve_metadata(
    *,
    submission_dir: str | Path | None,
    metadata: SubmissionMetadata | dict[str, Any] | None,
) -> tuple[SubmissionMetadata, str | None]:
    """Read metadata and README.md from the submission template when provided."""
    if submission_dir is not None:
        try:
            meta, _meta_path, readme_path = load_submission_dir(submission_dir)
            return meta, readme_path.read_text(encoding="utf-8")
        except (MetaInputError, OSError, UnicodeError) as exc:
            raise LeaderboardPackError(str(exc)) from exc

    if metadata is None:
        raise LeaderboardPackError(
            "submission metadata is required (pass --submission DIR, or metadata=...)"
        )
    if isinstance(metadata, SubmissionMetadata):
        return metadata, None
    if isinstance(metadata, dict):
        try:
            from nika.workflows.leaderboard.meta_input import parse_metadata_payload

            return parse_metadata_payload(metadata), None
        except MetaInputError as exc:
            raise LeaderboardPackError(str(exc)) from exc
    raise LeaderboardPackError("metadata must be SubmissionMetadata or a dict")


def _copy_trajectory_trial_files(
    *,
    session_dir: Path,
    dest_dir: Path,
    outcome: str,
    trial_id: str,
    path_re: re.Pattern[str],
) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = list(TRAJECTORY_REQUIRED_FILES)
    submission = session_dir / TRAJECTORY_OPTIONAL_SUCCESS_FILE
    if submission.is_file():
        names.append(submission.name)
    elif outcome == "success":
        raise LeaderboardPackError(
            f"Trial under {session_dir} outcome=success but missing {submission.name}"
        )
    for name in names:
        src = session_dir / name
        if not src.is_file():
            raise LeaderboardPackError(
                f"Trial under {session_dir} missing required trajectory file {name}"
            )
        _write_sanitized_trajectory_file(
            src, dest_dir / name, trial_id=trial_id, path_re=path_re
        )

    if not has_agent_trace(session_dir / "messages.jsonl"):
        raise LeaderboardPackError(
            f"ERROR_EMPTY_TRACE: trial under {session_dir} has no agent trajectory"
        )


def _existing_entries(path: Path) -> Iterator[tuple[Path, int]]:
    """Inspect the entire tree without following links or skipping unreadable entries."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        if mode & 0o700 != 0o700 or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            raise LeaderboardPackError(f"Cannot replace restricted directory: {path}")
        yield path, mode
        for child in path.iterdir():
            yield from _existing_entries(child)
    elif stat.S_ISREG(mode):
        if not mode & stat.S_IRUSR or not os.access(path, os.R_OK):
            raise LeaderboardPackError(f"Cannot replace unreadable file: {path}")
        yield path, mode
    else:
        raise LeaderboardPackError(f"Refusing symbolic link or special file: {path}")


def _check_destination(
    target: Path, staged: Path, identity: PackageIdentity, release_ids: set[str]
) -> None:
    """Only replace empty folders or an earlier export of this run."""
    if not target.exists(follow_symlinks=False):
        return
    entries = list(_existing_entries(target))
    if not stat.S_ISDIR(entries[0][1]):
        raise LeaderboardPackError(f"Expected an output directory: {target}")
    if len(entries) == 1:
        staged.chmod(staged.stat().st_mode & entries[0][1] & 0o777)
        return
    scores = identity.scores_package is None
    base = target / RESULTS_DIRNAME if scores else target
    try:
        manifest = base / IDENTITY_FILENAME
        if not manifest.is_file():
            raise ValueError
        previous = load_identity(manifest)
    except (OSError, ValueError) as exc:
        raise LeaderboardPackError(
            f"Refusing to overwrite unrecognized package: {target}"
        ) from exc
    if (
        previous.run.run_id != identity.run.run_id
        or previous.benchmark != identity.benchmark
        or previous.scores_package != identity.scores_package
        or previous.trajectories_relpath != identity.trajectories_relpath
    ):
        raise LeaderboardPackError(f"Output belongs to another submission: {target}")
    # Vendor coverage can change on a retry. The old trial's own record must
    # identify it before we retire a directory absent from the new package.
    trials = base / TRIALS_DIRNAME
    record, key = (
        (TRIAL_RESULT_FILENAME, "trial_id") if scores else ("run.json", "session_dir")
    )
    files = (
        {record}
        if scores
        else {*TRAJECTORY_REQUIRED_FILES, TRAJECTORY_OPTIONAL_SUCCESS_FILE}
    )
    for path, mode in entries:
        relative = path.relative_to(target)
        replacement = staged / relative
        if replacement.exists():
            new = replacement.stat().st_mode
            if stat.S_IFMT(new) == stat.S_IFMT(mode):
                replacement.chmod(new & mode & 0o777)
                continue
        if stat.S_ISREG(mode):
            if scores and relative == Path("audit.json"):
                continue
            if path.parent.parent == trials and path.name in files:
                continue
        elif (
            path.parent == trials
            and path.name in release_ids
            and (path / record).is_file()
        ):
            try:
                if read_json_object(path / record).get(key) == path.name:
                    continue
            except (ValueError, RecursionError):
                pass
        raise LeaderboardPackError(f"Refusing to remove unrelated output: {path}")


@contextmanager
def _publish_pair(
    scores: Path,
    identity: PackageIdentity,
    trajectories: PackageIdentity,
    *,
    run: Path,
    release_ids: set[str],
    source: str | Path | None,
    inputs_snapshot: Path | None = None,
) -> Iterator[Path]:
    """Build both packages in private, then replace them together under a writer lock."""
    parent = scores.parent
    targets = (scores, scores.with_name(scores.name + TRAJECTORIES_DIR_SUFFIX))
    inputs = [run / "run.json", run / TRIALS_DIRNAME]
    if source is not None:
        inputs.extend(
            (Path(source) / METADATA_FILENAME, Path(source) / README_FILENAME)
        )
    # A run can keep trials or individual artifacts on another volume.
    for trial_id in release_ids:
        session = run / TRIALS_DIRNAME / trial_id
        if session.is_dir():
            if session.is_symlink():
                inputs.append(session)
            for name in (*TRAJECTORY_REQUIRED_FILES, TRAJECTORY_OPTIONAL_SUCCESS_FILE):
                path = session / name
                if path.is_symlink():
                    inputs.append(path)
    for path in inputs:
        resolved = path.resolve()
        for target in targets:
            if resolved.is_relative_to(target) or target.is_relative_to(resolved):
                raise LeaderboardPackError(f"Output overlaps an input: {target}")

    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix=".nika-pack-") as work:
        stage = Path(work)
        yield stage
        fd = os.open(parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for target, expected in zip(targets, (identity, trajectories), strict=True):
                _check_destination(target, stage / target.name, expected, release_ids)
            if inputs_snapshot:
                verify_snapshot(run, inputs_snapshot, release_ids)
            # Keep backups outside the staging tree if a restore itself fails.
            backup = Path(tempfile.mkdtemp(dir=parent, prefix=".nika-previous-"))
            try:
                for target in targets:
                    if target.exists():
                        target.rename(backup / target.name)
                    (stage / target.name).rename(target)
            except BaseException as exc:
                for target in reversed(targets):
                    try:
                        staged = stage / target.name
                        if not staged.exists():
                            target.rename(staged)
                        previous = backup / target.name
                        if previous.exists():
                            previous.rename(target)
                    except OSError as error:
                        exc.add_note(
                            f"Could not restore {target} from {backup}: {error}"
                        )
                if any(backup.iterdir()):
                    raise LeaderboardPackError(
                        f"Package replacement failed. Restore previous outputs from {backup}"
                    ) from exc
                backup.rmdir()
                raise
            try:
                shutil.rmtree(backup)
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Published both packages. Could not clean up backup %s: %s",
                    backup,
                    exc,
                )
        finally:
            os.close(fd)


def _official_run(
    results_root: Path, release_source: ReleaseSource, issues: IssueCollector
):
    if not results_root.is_dir():
        raise LeaderboardPackError(f"result_dir does not exist: {results_root}")

    try:
        run_cfg = load_run_record(results_root)
    except UnsupportedContractVersion as exc:
        raise LeaderboardPackError(f"run.json: {exc}") from exc
    if run_cfg is None:
        raise LeaderboardPackError(f"No run.json under {results_root}")
    if run_cfg.get("official") is not True:
        raise LeaderboardPackError(
            "Only official release runs can be packed (run.official must be true)"
        )
    submission_mode = (run_cfg.get("submission") or {}).get("mode", "structured")
    if submission_mode != "structured":
        # Leaderboard scores assume the agent's own model submits its answer.
        raise LeaderboardPackError(
            f"Only structured-submission runs can be packed (got {submission_mode!r})"
        )

    version = str(run_cfg.get("version") or "")
    split = str(run_cfg.get("split") or "")
    if not version or not split:
        raise LeaderboardPackError("run.json missing version/split")

    issues = IssueCollector()
    release, reference, trials = load_reference(version, split, release_source, issues)
    if release is None or reference is None:
        raise LeaderboardPackError(ValidationReport(issues=issues.issues).render_text())

    if "scoring" in run_cfg and run_cfg["scoring"] != release.scoring:
        raise LeaderboardPackError("run.json scoring does not match the release")

    for field, expected in (
        ("benchmark_id", release.id),
        ("case_count", release.case_count),
        ("n_trials", release.n_trials),
    ):
        actual = run_cfg.get(field)
        if actual != expected:
            raise LeaderboardPackError(
                f"run.json {field}={actual!r} does not match release {expected!r}"
            )

    return run_cfg, release, reference, trials


def _pack_trials(
    results_root: Path,
    release: BenchmarkRelease,
    reference: ReleaseReference,
    trials: list[Trial],
    run_cfg: dict,
    issues: IssueCollector,
):
    runs_root = results_root / TRIALS_DIRNAME
    finished_ids = {
        path.name
        for path in (runs_root.iterdir() if runs_root.is_dir() else ())
        if path.is_dir() and is_valid_trial(path)
    }
    # Trials left over from other task definitions do not block packing; only
    # expected trials are packed.
    release_ids = {trial.trial_id for trial in trials}
    trials = submission_trials(trials, finished_ids)
    coverage = compare_trial_ids(
        trials,
        finished_ids,
        changed_tasks=run_commit_changes(release, reference, run_cfg, issues),
    )
    if coverage.drifted_tasks:
        issues.append(release_drift_issue(release, reference, coverage.drifted_tasks))
    issues.extend("ERROR_TRIALS_MISSING", coverage.missing)
    if issues.has_errors:
        raise LeaderboardPackError(
            ValidationReport(issues=issues.issues, reference=reference).render_text()
        )

    trial_results: list[TrialResult] = []
    session_by_trial_id: dict[str, Path] = {}

    for trial in trials:
        session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
        row = trial_row(trial)
        try:
            if release.manifest.get("engine"):
                check_trial_engine(
                    read_json_object(session_dir / "run.json"),
                    run_cfg,
                    trial.trial_id,
                    issues,
                )
            result = trial_result_from_dir(
                trial_id=trial.trial_id,
                case_key=trial.case_key,
                trial_index=trial.trial_index,
                scenario=str(row["scenario"]),
                failure=str(row["failure"]),
                session_dir=session_dir,
                scoring_id=release.scoring["id"],
            )
        except TrialResultError as exc:
            raise LeaderboardPackError(str(exc)) from exc
        except (OSError, ValueError, RecursionError) as exc:
            raise LeaderboardPackError(
                f"Invalid trial data under {session_dir}"
            ) from exc
        trial_results.append(result)
        session_by_trial_id[trial.trial_id] = session_dir

    seals = {
        trial_id: trace_seal_errors(session_dir)
        for trial_id, session_dir in session_by_trial_id.items()
    }
    # Runs recorded before sealing have no seal; within a sealed run, every
    # trial must keep its seal.
    if any(failures is not None for failures in seals.values()):
        issues.extend(
            "ERROR_TRACE_EDITED",
            [
                f"{trial_id}/{name}"
                for trial_id, failures in seals.items()
                for name in (["run.json trace_seal"] if failures is None else failures)
            ],
        )
    if issues.has_errors:
        raise LeaderboardPackError(
            ValidationReport(issues=issues.issues, reference=reference).render_text()
        )

    return release_ids, trials, trial_results, session_by_trial_id


def _public_submission(submission_dir, metadata, readme_text):
    meta_model, readme_body = _resolve_metadata(
        submission_dir=submission_dir,
        metadata=metadata,
    )
    email = meta_model.info.email
    if not email:
        raise LeaderboardPackError(
            "info.email is required: give a contact address the NIKA maintainers "
            "can use for this submission (it is encrypted so only they can read it)"
        )
    contact = encrypt_contact(email)
    meta_model = public_metadata(meta_model)

    if readme_body is None:
        readme_body = readme_text
    if readme_body is None:
        raise LeaderboardPackError(
            f"{README_FILENAME} is required "
            "(pass --submission DIR containing README.md, or readme_text=...)"
        )
    public_text = readme_body + json.dumps(meta_model.model_dump(mode="json"))
    if email.lower() in public_text.lower():
        raise LeaderboardPackError(
            "the contact email appears in README.md or metadata.yaml; keep it only "
            "in info.email, which is encrypted"
        )

    return meta_model, readme_body, contact


def _identities(
    release: BenchmarkRelease,
    run_cfg: dict,
    results_root: Path,
    meta_model: SubmissionMetadata,
    readme_body: str,
    out_dir: str | Path | None,
):
    created = _utc_now()
    slug = submission_slug(meta_model)
    package_name = (
        Path(out_dir).name if out_dir is not None else f"{created:%Y%m%d}_{slug}"
    )
    if out_dir is not None and not re.fullmatch(
        rf"\d{{8}}_{re.escape(slug)}",
        package_name,
    ):
        raise LeaderboardPackError(
            "--out directory name must be YYYYMMDD_<slug> matching agent.framework and agent.model"
        )
    try:
        traj_relpath = remote_trajectories_relpath(release.version, package_name)
    except ValueError as exc:
        raise LeaderboardPackError(str(exc)) from exc

    split = release.split
    if split not in ("dev", "test"):
        raise LeaderboardPackError(f"Invalid release split: {split!r}")
    timeout = run_cfg.get("case_timeout_sec")
    identity = PackageIdentity(
        created_at=created.isoformat(),
        benchmark=BenchmarkIdentity(
            id=release.id,
            version=release.version,
            ref=release.ref,
            split=split,
            case_count=release.case_count,
            n_trials=release.n_trials,
            scoring_id=release.scoring["id"],
            leaderboard_primary=release.primary_metric,
        ),
        run=RunIdentity(
            run_id=str(run_cfg.get("run_id") or ""),
            official=True,
            agent_type=str(run_cfg.get("agent_type") or ""),
            model=run_cfg.get("model"),
            llm_provider=run_cfg.get("llm_provider"),
            max_steps=run_cfg.get("max_steps"),
            reasoning_effort=run_cfg.get("reasoning_effort"),
            case_timeout_sec=int(timeout) if timeout is not None else 2400,
            nika_git_commit=run_cfg.get("nika_git_commit"),
            source_result_dir=_relative_result_hint(results_root),
            schema_version=run_cfg["schema_version"],
            provenance=run_cfg.get("provenance"),
        ),
        trajectories_relpath=traj_relpath,
        scores_package=None,
    )
    if not identity.run.run_id or not identity.run.agent_type:
        raise LeaderboardPackError("run.json must include run_id and agent_type")

    traj_identity = identity.model_copy(update={"scores_package": package_name})
    for label, record in (("submission", identity), ("trajectories", traj_identity)):
        safety = scan_value_for_issues(
            {
                "metadata": meta_model.model_dump(mode="json"),
                "identity": record.model_dump(mode="json"),
                "readme": readme_body,
            },
            label=label,
        )
        if safety:
            raise LeaderboardPackError("; ".join(safety))

    return package_name, identity, traj_identity


def pack_leaderboard_submission(
    result_dir: str | Path,
    *,
    submission_dir: str | Path | None = None,
    metadata: SubmissionMetadata | dict[str, Any] | None = None,
    readme_text: str | None = None,
    out_dir: str | Path | None = None,
    release_source: ReleaseSource = "official",
    _source_dir: str | Path | None = None,
) -> PackResult:
    """Build scores + trajectories packages from an official release run.

    Expected trials come from the official release (``v<version>`` tag);
    a run made from other task definitions fails with ``ERROR_RELEASE_DRIFT``.

    Prefer ``submission_dir`` containing edited ``metadata.yaml`` + ``README.md``.
    Programmatic callers may pass ``metadata`` and optional ``readme_text``.

    Returns :class:`PackResult` with ``scores_dir`` and sibling
    ``trajectories_dir`` (``{scores}_trajectories/``).
    """
    results_root = resolve_results_root(result_dir)
    issues = IssueCollector()
    run_cfg, release, reference, trials = _official_run(
        results_root, release_source, issues
    )
    with tempfile.TemporaryDirectory(dir=results_root, prefix=".pack-inputs-") as work:
        snapshot = Path(work)
        snapshot_trials(results_root, snapshot, {trial.trial_id for trial in trials})
        return _pack_snapshot(
            results_root,
            snapshot,
            release,
            reference,
            trials,
            run_cfg,
            issues,
            submission_dir,
            metadata,
            readme_text,
            out_dir,
            _source_dir,
        )


def _pack_snapshot(
    results_root,
    snapshot,
    release,
    reference,
    trials,
    run_cfg,
    issues,
    submission_dir,
    metadata,
    readme_text,
    out_dir,
    _source_dir,
):
    release_ids, trials, trial_results, session_by_trial_id = _pack_trials(
        snapshot, release, reference, trials, run_cfg, issues
    )
    meta_model, readme_body, contact = _public_submission(
        submission_dir, metadata, readme_text
    )
    package_name, identity, traj_identity = _identities(
        release, run_cfg, results_root, meta_model, readme_body, out_dir
    )
    output = REPO_ROOT / out_dir if out_dir is not None else results_root / package_name
    # Resolve only the parent. Following a leaf symlink could delete its target.
    output = output.parent.resolve() / output.name

    try:
        metrics = aggregate_release_trials(release, trials, trial_results)
    except ValueError as exc:
        raise LeaderboardPackError(str(exc)) from exc
    confusion = build_rca_confusion(trial_results)

    try:
        with _publish_pair(
            output,
            identity,
            traj_identity,
            run=results_root,
            release_ids=release_ids,
            source=submission_dir or _source_dir,
            inputs_snapshot=snapshot,
        ) as stage:
            package_root = stage / package_name
            traj_root = stage / f"{package_name}{TRAJECTORIES_DIR_SUFFIX}"
            results_out = package_root / RESULTS_DIRNAME
            trials_out = results_out / TRIALS_DIRNAME
            trials_out.mkdir(parents=True)

            (package_root / CONTACT_FILENAME).write_text(contact, encoding="utf-8")

            _write_yaml(results_out / IDENTITY_FILENAME, identity)
            _write_json(results_out / METRICS_FILENAME, metrics)
            _write_json(results_out / RCA_CONFUSION_FILENAME, confusion)

            # Sibling trajectories package (HF layout; no results/ wrapper).
            traj_trials = traj_root / TRIALS_DIRNAME
            traj_trials.mkdir(parents=True)
            for root in (package_root, traj_root):
                _write_yaml(root / METADATA_FILENAME, meta_model)
                (root / README_FILENAME).write_text(readme_body, encoding="utf-8")
            _write_yaml(traj_root / IDENTITY_FILENAME, traj_identity)

            for result in trial_results:
                trial_path = trials_out / result.trial_id
                trial_path.mkdir()
                _write_json(trial_path / TRIAL_RESULT_FILENAME, result)
                session_dir = session_by_trial_id[result.trial_id]
                path_re = _host_path_redact(
                    results_root, _recorded_host_roots(session_dir)
                )
                _copy_trajectory_trial_files(
                    session_dir=session_dir,
                    dest_dir=traj_trials / result.trial_id,
                    outcome=result.outcome,
                    trial_id=result.trial_id,
                    path_re=path_re,
                )

    except (OSError, UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise LeaderboardPackError(f"Cannot build package {output}: {exc}") from exc
    return PackResult(
        scores_dir=output, trajectories_dir=output.with_name(traj_root.name)
    )
