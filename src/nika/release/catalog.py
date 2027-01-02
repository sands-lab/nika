"""Frozen benchmark releases (``nika-bench@x.y.z``) with Dev/Test splits."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from nika import engine_protocol
from nika.config import BENCHMARK_DIR, BENCHMARK_VERSION, REPO_ROOT
from nika.engine_protocol import (
    RESERVED_METRIC_KEYS,
    AccessPolicy,
    AgentAccess,
    EngineDescription,
    TaskList,
    UnsupportedContractVersion,
    negotiate_api_version,
    require_supported,
)
from nika.evaluator.validity import DEFAULT_MAX_HARNESS_RATE
from nika.mcp.registry import (
    MCP_SERVER_SPECS,
    SUBMISSION_SERVER,
    select_diagnosis_servers,
)
from nika.net_env.net_env_pool import (
    deployment_needs_licensed_images,
    get_net_env_instance,
    list_all_net_envs,
    scenario_default_topo_size,
    scenario_requires_topo_size,
)
from nika.net_env.utils.kathara.docker_files.docker_images import (
    ensure_nika_docker_images,
    nika_image,
)
from nika.release.errors import ReleaseError as ReleaseError
from nika.release.load_config import (
    frozen_catalog_row,
    load_benchmark_yaml,
    read_benchmark_document,
)
from nika.release.network_identity import validate_vendor_twins
from nika.release.provenance import (
    SCHEMA_VERSION,
    check_schema_version,
)
from nika.release.splits import REQUIRED_SPLIT_BACKENDS as REQUIRED_SPLIT_BACKENDS
from nika.release.splits import REQUIRED_SPLIT_FAMILIES as REQUIRED_SPLIT_FAMILIES
from nika.release.splits import REQUIRED_SPLIT_SCALES as REQUIRED_SPLIT_SCALES
from nika.release.splits import _benchmark_failures, _faults, _validate_release_splits
from nika.release.splits import verify_dev_test_isolation as verify_dev_test_isolation
from nika.task_identity import index_rows_by_task_id
from nika.utils.yaml_io import load_yaml

BENCHMARK_ID = "nika-bench"
BENCHMARK_ID_ALIASES = frozenset({"nika-bench", "nika"})
DEFAULT_RELEASE_VERSION = BENCHMARK_VERSION
RELEASES_DIR = BENCHMARK_DIR / "releases"
RELEASE_MANIFEST_FILE = "RELEASE.yaml"
RUN_CONFIG_FILENAME = "run.json"

SplitName = Literal["dev", "test"]
VALID_SPLITS: tuple[SplitName, ...] = ("dev", "test")

SCORING = {
    "id": "rule-based",
    "leaderboard_primary": "rca_f1",
    "judge_allowed": False,
    "aggregation": "task",
}

TOOLS_V1 = {
    "allowed_mcp_servers": [
        "containerlab_srl_mcp_server",
        "containerlab_sonic_mcp_server",
        "k8s_mcp_server",
        "kathara_base_mcp_server",
        "packet_capture_mcp_server",
        "kathara_frr_mcp_server",
        "kathara_bmv2_mcp_server",
        "kathara_sdn_mcp_server",
        "kathara_telemetry_mcp_server",
        "task_mcp_server",
    ],
}

RESOURCES_V1: dict[str, Any] = {}

DEFAULTS_V1 = {
    "n_trials": 3,
}

SUBMISSION_MODES = ("structured", "unstructured")
# The name a run records for the access policy its release fixes.
RELEASE_ACCESS_ROLE = "release"


@dataclass(frozen=True)
class BenchmarkRelease:
    """Resolved frozen release ready for preflight and execution."""

    id: str
    version: str
    root: Path
    split: SplitName
    cases_path: Path
    cases: list[dict[str, Any]]
    case_count: int
    splits: dict[str, Any]
    defaults: dict[str, Any]
    scoring: dict[str, Any]
    tools: dict[str, Any]
    resources: dict[str, Any]
    images: dict[str, Any]
    manifest: dict[str, Any]

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    @property
    def primary_metric(self) -> str:
        return self.scoring["leaderboard_primary"]

    @property
    def n_trials(self) -> int:
        return self.defaults.get("n_trials", 1)

    @property
    def evaluation(self) -> dict[str, Any]:
        return dict(self.manifest.get("evaluation") or {})

    @property
    def access(self) -> AgentAccess:
        """What the agent may touch during diagnosis; unset allows everything."""
        return AgentAccess(
            role=RELEASE_ACCESS_ROLE,
            policy=AccessPolicy(**(self.evaluation.get("access") or {})),
        )

    @property
    def max_trial_sec(self) -> int | None:
        """The longest trial for which the release's tasks stay valid."""
        value = self.evaluation.get("max_trial_sec")
        return None if value is None else int(value)

    @property
    def submission_modes(self) -> tuple[str, ...]:
        return tuple(self.evaluation.get("submission_modes") or SUBMISSION_MODES)

    @property
    def max_harness_rate(self) -> float:
        """Highest rate of each harness validity flag a valid run may have."""
        value = (self.evaluation.get("validity") or {}).get("max_harness_rate")
        return DEFAULT_MAX_HARNESS_RATE if value is None else float(value)


def releases_dir() -> Path:
    return RELEASES_DIR


def list_releases() -> list[str]:
    """Return sorted release version directory names under ``benchmark/releases/``."""
    root = releases_dir()
    if not root.is_dir():
        return []
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and (path / RELEASE_MANIFEST_FILE).is_file()
    )


def normalize_split(split: str | None, *, default: SplitName) -> SplitName:
    if split is None or str(split).strip() == "":
        return default
    value = str(split).strip().lower()
    if value not in VALID_SPLITS:
        raise ReleaseError(f"Invalid split {split!r}; expected one of {VALID_SPLITS}")
    return value  # type: ignore[return-value]


def _validate_version(version: str) -> None:
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9A-Za-z][0-9A-Za-z._-]*", version
    ):
        raise ReleaseError(f"Invalid release version: {version!r}")


def normalize_version_selector(selector: str) -> str:
    """Map short aliases like ``0.1`` → ``0.1.0`` when that release exists."""
    raw = selector.strip()
    if raw.count(".") == 1:
        versions = list_releases()
        if raw not in versions and f"{raw}.0" in versions:
            return f"{raw}.0"
    return raw


def parse_release_ref(ref: str) -> tuple[str, str]:
    """Parse ``0.1.0``, ``nika@0.1``, or ``nika-bench@0.1.0``."""
    raw = (ref or "").strip()
    if not raw:
        raise ReleaseError("Empty release reference")
    if raw.startswith("sha256:") or "@sha256:" in raw:
        raise ReleaseError(
            f"Digest-based release references are not supported: {ref!r}. "
            f"Use a named version such as {DEFAULT_RELEASE_VERSION} or "
            f"nika-bench@{DEFAULT_RELEASE_VERSION}."
        )
    if "@" not in raw:
        return BENCHMARK_ID, normalize_version_selector(raw)
    bench_id, selector = raw.split("@", 1)
    bench_id = bench_id.strip() or BENCHMARK_ID
    selector = selector.strip()
    if not selector:
        raise ReleaseError(f"Invalid release reference: {ref!r}")
    if bench_id not in BENCHMARK_ID_ALIASES:
        raise ReleaseError(
            f"Unknown benchmark id {bench_id!r}; expected one of "
            f"{sorted(BENCHMARK_ID_ALIASES)}"
        )
    return BENCHMARK_ID, normalize_version_selector(selector)


def collect_images_for_scenarios(scenario_names: set[str]) -> list[str]:
    return collect_images_for_cases(
        [{"scenario": name, "topo_size": "s"} for name in sorted(scenario_names)]
    )


def collect_images_for_cases(cases: list[dict[str, Any]]) -> list[str]:
    """Collect images from each selected deployment, including vendor profiles."""
    from nika.failures.registry import get_failure_class
    from nika.incident import is_healthy_case, row_failures
    from nika.net_env.deploy_options import DEPLOY_KEYS
    from nika.net_env.net_env_pool import list_all_net_envs
    from nika.net_env.utils.k8s_workload_cache import SKOPEO_IMAGE

    all_envs = list_all_net_envs()
    images: set[str] = set()
    seen = set()
    for row in cases:
        name = row["scenario"]
        kwargs = {key: row[key] for key in DEPLOY_KEYS if key in row}
        if scenario_requires_topo_size(name):
            kwargs["topo_size"] = (
                row.get("topo_size") or scenario_default_topo_size(name) or "s"
            )
        key = (name, json.dumps(kwargs, sort_keys=True))
        if key not in seen:
            seen.add(key)
            images.update(get_net_env_instance(name, **kwargs)._collect_lab_images())
            if all_envs[name].k8s_image_cache:
                images.add(SKOPEO_IMAGE)
        if any(
            key_name in row
            for key_name in ("failure", "failures", "problem", "problems")
        ):
            for member in row_failures(row):
                if is_healthy_case(member):
                    continue
                cls = get_failure_class(member)
                if cls is not None:
                    images.update(getattr(cls, "REQUIRED_HOST_IMAGES", ()))
    if any(row.get("telemetry") for row in cases):
        images.add(nika_image("telemetry-collector"))
    return sorted(images)


def _mapping(value: object, field: str) -> dict[str, Any]:
    """A missing optional manifest section can use defaults. Other types cannot."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReleaseError(f"RELEASE.yaml {field} must be a mapping")
    return value


def _check_contract_versions(manifest: dict[str, Any], *, name: str) -> None:
    """Verify the frontend's output schema even for an in-process release."""
    try:
        if "schema_version" in manifest:
            # A reader may support more versions than this frontend writes.
            require_supported(
                "run-record schema",
                manifest["schema_version"],
                frozenset({SCHEMA_VERSION}),
            )
        engine = manifest.get("engine")
        if engine is None:
            return
        if not isinstance(engine, dict):
            raise ReleaseError(f"Release {name}: 'engine' must be a mapping")
        api = engine.get("api")
        version = api.get("version") if isinstance(api, dict) else None
        if isinstance(version, bool) or not isinstance(version, int):
            raise ReleaseError(
                f"Release {name}: engine.api.version must be an integer, got {version!r}"
            )
        negotiate_api_version([version])
        tag, image = engine.get("tag"), engine.get("image")
        if not tag and not image:
            raise ReleaseError(f"Release {name}: specify engine.tag or engine.image")
        for key in ("tag", "image"):
            value = engine.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ReleaseError(f"Release {name}: invalid engine.{key}")
    except UnsupportedContractVersion as exc:
        raise ReleaseError(f"Release {name}: {exc}") from exc


def _check_evaluation(manifest: dict[str, Any], *, name: str) -> None:
    """Refuse an ``evaluation`` block this NIKA cannot enforce."""
    evaluation = _mapping(manifest.get("evaluation"), "evaluation")
    try:
        AccessPolicy(**_mapping(evaluation.get("access"), "evaluation.access"))
    except (TypeError, ValueError) as exc:
        raise ReleaseError(f"Release {name}: invalid evaluation.access: {exc}") from exc
    limit = evaluation.get("max_trial_sec")
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
    ):
        raise ReleaseError(
            f"Release {name}: evaluation.max_trial_sec must be a positive integer, "
            f"got {limit!r}"
        )
    modes = evaluation.get("submission_modes")
    if modes is not None and (
        not isinstance(modes, list)
        or not modes
        or any(mode not in SUBMISSION_MODES for mode in modes)
    ):
        raise ReleaseError(
            f"Release {name}: evaluation.submission_modes must list modes from "
            f"{list(SUBMISSION_MODES)}, got {modes!r}"
        )
    validity = _mapping(evaluation.get("validity"), "evaluation.validity")
    if set(validity) - {"max_harness_rate"}:
        raise ReleaseError(
            f"Release {name}: evaluation.validity may only set max_harness_rate, "
            f"got {validity!r}"
        )
    rate = validity.get("max_harness_rate")
    if rate is not None and (
        isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or not 0.0 <= rate <= 1.0
    ):
        raise ReleaseError(
            f"Release {name}: evaluation.validity.max_harness_rate must be a "
            f"number from 0 to 1, got {rate!r}"
        )


def _check_split_hash(meta: dict[str, Any], path: Path, *, name: str) -> None:
    expected = meta.get("sha256")
    if expected is None:
        return
    if not path.is_file():
        raise ReleaseError(f"Missing split file: {path}")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != str(expected):
        raise ReleaseError(
            f"Release {name}: {path.name} does not match the sha256 in RELEASE.yaml "
            f"(expected {expected}, got {actual}). The task file differs from the "
            "published release."
        )


def verify_engine(release: BenchmarkRelease, engine: EngineDescription) -> None:
    """Refuse to run *release* on an engine that does not match its manifest."""
    supported = engine_protocol.SUPPORTED_API_VERSIONS
    if not set(engine.api_versions).intersection(supported):
        raise ReleaseError(
            f"The benchmark engine of {release.ref} speaks engine API versions "
            f"{engine.api_versions}; this NIKA supports {sorted(supported)}."
        )
    pin = release.manifest.get("engine")
    if pin and pin["api"]["version"] not in engine.api_versions:
        raise ReleaseError(
            f"The benchmark engine of {release.ref} does not support its pinned "
            f"Engine API version {pin['api']['version']}."
        )
    if (engine.release_id, engine.release_version) != (release.id, release.version):
        raise ReleaseError(
            f"The benchmark engine serves {engine.release_id}@"
            f"{engine.release_version}, not {release.ref}."
        )
    for name, meta in (release.manifest.get("splits") or {}).items():
        expected = (meta or {}).get("sha256")
        cases_file = str(release.splits[name]["cases_file"])
        actual = engine.task_file_sha256.get(cases_file)
        if expected is not None and actual != str(expected):
            raise ReleaseError(
                f"The benchmark engine's {cases_file} for {release.ref} does not "
                f"match the sha256 in RELEASE.yaml (expected {expected}, got {actual})."
            )


def verify_task_list(release: BenchmarkRelease, tasks: TaskList) -> None:
    """Refuse a task list that does not come from *release*'s split file."""
    if (tasks.release, tasks.split) != (release.version, release.split):
        raise ReleaseError(
            f"The benchmark engine listed the tasks of {tasks.release} "
            f"{tasks.split!r}, not {release.version} {release.split!r}."
        )
    meta = (release.manifest.get("splits") or {}).get(release.split) or {}
    expected = meta.get("sha256")
    if expected is not None and tasks.task_file_sha256 != str(expected):
        raise ReleaseError(
            f"The benchmark engine listed {release.ref} {release.split!r} tasks "
            f"from a file that does not match the sha256 in RELEASE.yaml "
            f"(expected {expected}, got {tasks.task_file_sha256})."
        )
    if release.case_count and len(tasks.tasks) != release.case_count:
        raise ReleaseError(
            f"The benchmark engine listed {len(tasks.tasks)} {release.split!r} "
            f"tasks; RELEASE.yaml declares {release.case_count}."
        )
    ids = [task.task_id for task in tasks.tasks]
    if len(set(ids)) != len(ids):
        raise ReleaseError(f"The benchmark engine listed duplicate task ids: {ids}")


def _normalize_split_meta(meta: dict[str, Any] | None, *, name: str) -> dict[str, Any]:
    meta = _mapping(meta, f"splits.{name}")
    count = meta.get("case_count", 0)
    if type(count) is not int or count < 0:
        raise ReleaseError(f"Invalid splits.{name}.case_count: {count!r}")
    filename = meta.get("cases_file", f"{name}.yaml")
    if (
        not isinstance(filename, str)
        or not filename.strip()
        or Path(filename).name != filename
        or filename in (".", "..")
        or "\\" in filename
        or "\x00" in filename
    ):
        raise ReleaseError(f"Invalid splits.{name}.cases_file: {filename!r}")
    entry = {"cases_file": filename, "case_count": count}
    if "sha256" in meta:
        entry["sha256"] = meta["sha256"]
    return entry


def resolve_release_dir(selector: str) -> Path:
    """Resolve a named version to a release directory."""
    if selector.startswith("sha256:"):
        raise ReleaseError(
            f"Digest-based release selectors are not supported: {selector!r}. "
            f"Use a named version such as {DEFAULT_RELEASE_VERSION}."
        )
    if not Path(selector).is_absolute():
        _validate_version(selector)
    root = releases_dir() / selector
    if not root.is_dir():
        raise ReleaseError(
            f"Release {selector!r} not found under {releases_dir()}. "
            f"Available: {', '.join(list_releases()) or '(none)'}"
        )
    return root


def _read_release_manifest(
    root: Path, *, expected_version: str | None = None
) -> dict[str, Any]:
    """Read and validate a manifest without loading a task file or an engine."""
    manifest_path = root / RELEASE_MANIFEST_FILE
    if not manifest_path.is_file():
        raise ReleaseError(f"Missing RELEASE.yaml in {root}")
    try:
        manifest = load_yaml(manifest_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, ValueError, OSError, OverflowError, RecursionError) as exc:
        raise ReleaseError(f"Invalid RELEASE.yaml in {root}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ReleaseError(f"Invalid RELEASE.yaml (expected mapping): {manifest_path}")
    version = manifest.get("version", root.name)
    _validate_version(version)
    identity = manifest.get("id", BENCHMARK_ID)
    if not isinstance(identity, str) or identity not in BENCHMARK_ID_ALIASES:
        raise ReleaseError(f"Invalid benchmark id: {identity!r}")
    if expected_version is not None and version != expected_version:
        raise ReleaseError(f"Release {expected_version!r} declares version {version!r}")
    _check_contract_versions(manifest, name=version)
    _check_evaluation(manifest, name=version)
    splits_raw = _mapping(manifest.get("splits"), "splits")
    if not splits_raw or not all(isinstance(key, str) for key in splits_raw):
        raise ReleaseError("RELEASE.yaml must declare a non-empty 'splits' mapping")
    defaults = _mapping(manifest.get("defaults"), "defaults")
    scoring = manifest.get("scoring", SCORING)
    if not isinstance(scoring, dict):
        raise ReleaseError("scoring must be a mapping")
    for field in ("id", "leaderboard_primary"):
        value = scoring.get(field)
        if not isinstance(value, str) or not value or any(c.isspace() for c in value):
            raise ReleaseError(f"Invalid scoring.{field}: {value!r}")
    if scoring.get("aggregation", "trial") not in ("trial", "task"):
        raise ReleaseError("scoring.aggregation must be trial or task")
    if scoring["leaderboard_primary"] in RESERVED_METRIC_KEYS:
        raise ReleaseError("scoring.leaderboard_primary must name an engine metric")
    tools = _mapping(manifest.get("tools"), "tools")
    _mapping(manifest.get("resources"), "resources")
    images = _mapping(manifest.get("images"), "images")

    trials = defaults.get("n_trials", 1)
    if type(trials) is not int or trials < 1:
        raise ReleaseError(f"Invalid defaults.n_trials: {trials!r}")
    for key, items in (
        ("images.required", images.get("required", [])),
        ("tools.allowed_mcp_servers", tools.get("allowed_mcp_servers", [])),
    ):
        if not isinstance(items, list) or not all(
            isinstance(item, str) and item.strip() for item in items
        ):
            raise ReleaseError(f"{key} must be a list of non-empty strings")
    return manifest


def load_release_from_dir(
    root: Path,
    *,
    split: str | None = "dev",
    read_tasks: bool | None = True,
    expected_version: str | None = None,
) -> BenchmarkRelease:
    """Load a release from an explicit directory containing ``RELEASE.yaml``.

    With ``read_tasks=False``, only the manifest is read: ``cases`` stays
    empty and ``case_count`` is the count the manifest declares. A release
    run reads its tasks from the benchmark engine instead. With None, verify
    the split files and parse rows only for releases without an engine pin.
    """
    root = Path(root)
    if split is not None:
        split = normalize_split(split, default="dev")
    manifest = _read_release_manifest(root, expected_version=expected_version)
    version = manifest.get("version", root.name)
    splits_raw = manifest["splits"]
    if split is None:
        split = normalize_split(
            manifest.get("default_split_for_release"), default="test"
        )
        if split == "test" and splits_raw.keys() == {"dev"}:
            split = "dev"
    if split not in splits_raw:
        raise ReleaseError(
            f"Release {root.name} has no {split!r} split; available: {sorted(splits_raw)}"
        )

    splits = {}
    for name, meta in splits_raw.items():
        entry = _normalize_split_meta(meta, name=name)
        filename = entry["cases_file"]
        if (root / filename).is_symlink():
            raise ReleaseError(
                f"Invalid splits.{name}.cases_file: symbolic link {filename!r}"
            )
        splits[name] = entry
    cases_path = root / splits[split]["cases_file"]
    pinned = manifest.get("engine") is not None
    if read_tasks is not False:
        if not cases_path.is_file():
            raise ReleaseError(f"Missing {split} cases file: {cases_path}")
        for name, entry in splits.items():
            _check_split_hash(
                splits_raw[name] or {}, root / entry["cases_file"], name=version
            )

    cases = []
    if read_tasks or (read_tasks is None and not pinned):

        def rows(path: Path):
            if pinned:
                # Historical catalog fields belong to the engine even for an inferred count.
                return [
                    frozen_catalog_row(row)
                    for row in read_benchmark_document(path)["cases"]
                ]
            return load_benchmark_yaml(path, release=version)

        cases = rows(cases_path)
        if not pinned:
            validate_vendor_twins(cases)
        declared = splits[split]["case_count"]
        if declared and declared != len(cases):
            raise ReleaseError(
                f"{split} case_count {declared} does not match {cases_path.name} ({len(cases)})"
            )
        splits[split]["case_count"] = len(cases)
        for name, entry in splits.items():
            path = root / entry["cases_file"]
            if name != split and not entry["case_count"] and path.is_file():
                entry["case_count"] = len(rows(path))

    defaults = dict(manifest.get("defaults") or DEFAULTS_V1)
    defaults.pop("case_timeout_sec", None)
    tools = dict(manifest.get("tools") or TOOLS_V1)
    tools.pop("policy_id", None)
    resources = dict(manifest.get("resources") or {})
    resources.pop("policy_id", None)
    return BenchmarkRelease(
        id=manifest.get("id", BENCHMARK_ID),
        version=version,
        root=root,
        split=split,
        cases_path=cases_path,
        cases=cases,
        case_count=splits[split]["case_count"],
        splits=splits,
        defaults=defaults,
        scoring=manifest.get("scoring", SCORING),
        tools=tools,
        resources=resources,
        images=dict(manifest.get("images") or {"required": []}),
        manifest=manifest,
    )


def load_release(
    ref: str = DEFAULT_RELEASE_VERSION,
    *,
    split: SplitName | str | None = "dev",
    read_tasks: bool | None = True,
) -> BenchmarkRelease:
    """Load and resolve a frozen release by version or ``id@version``."""
    _bench_id, selector = parse_release_ref(ref)
    root = resolve_release_dir(selector)
    return load_release_from_dir(
        root,
        split=split,
        read_tasks=read_tasks,
        expected_version=None if Path(selector).is_absolute() else selector,
    )


# An explicit directory applies only to the current in-process engine. Keep
# ordinary catalog lookups (including audit trust checks) checkout-local.
local_engine_release: ContextVar[tuple[str, Path] | None] = ContextVar(
    "local_engine_release", default=None
)


@contextmanager
def use_local_engine_release(selection: tuple[str, Path] | None) -> Iterator[None]:
    token = local_engine_release.set(selection)
    try:
        yield
    finally:
        local_engine_release.reset(token)


def load_engine_release(
    version: str, *, split: str | None, read_tasks: bool | None = True
) -> BenchmarkRelease:
    """Resolve a lifecycle request without changing its release identity."""
    selected = local_engine_release.get()
    if selected is None or version != selected[0]:
        return load_release(version, split=split, read_tasks=read_tasks)
    release = load_release_from_dir(
        selected[1], split=split, read_tasks=read_tasks, expected_version=version
    )
    if release.manifest.get("engine"):
        raise ReleaseError(f"Release {version} now requires a pinned engine")
    return release


def release_task_rows(release: str, split: str) -> dict[str, dict[str, Any]]:
    """The rows of a release split by task ID, in split-file order."""
    return index_rows_by_task_id(load_engine_release(release, split=split).cases)


def _case_servers(row: dict[str, Any]) -> set[str]:
    return {
        SUBMISSION_SERVER,
        *select_diagnosis_servers(
            row["scenario"],
            telemetry=row.get("telemetry") or (),
            device_profile=row.get("device_profile"),
            backend=row.get("backend"),
        ),
    }


def _tools_for_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Derive the release MCP allowlist from the cases' declared capabilities."""
    servers = {SUBMISSION_SERVER}
    for row in cases:
        servers.update(_case_servers(row))
    return {
        "allowed_mcp_servers": [name for name in MCP_SERVER_SPECS if name in servers]
    }


def _verify_mcp_policy(cases: list[dict[str, Any]], tools: dict[str, Any]) -> None:
    allowed = set(tools.get("allowed_mcp_servers") or [])
    unknown = allowed - set(MCP_SERVER_SPECS)
    if unknown:
        raise ReleaseError(
            f"Release allowlist references unknown MCP servers: {sorted(unknown)}"
        )
    for row in cases:
        extra = _case_servers(row) - allowed
        if extra:
            raise ReleaseError(
                f"Scenario {row['scenario']!r} needs MCP servers outside allowlist: "
                f"{sorted(extra)}"
            )


def ensure_release_images(
    release: BenchmarkRelease, required: list[str] | None = None
) -> None:
    """Prepare lab images for a release running in this process."""
    # A pinned engine may build the same tags from different Dockerfiles.
    if release.manifest.get("engine") is not None:
        return
    if required is None:
        required = list(release.images.get("required") or [])
    if not required:
        return
    try:
        # Same ensure/build/pull path as ordinary lab deploy.
        ensure_nika_docker_images(required)
    except Exception as exc:
        raise ReleaseError(f"Required Docker images unavailable: {exc}") from exc


def verify_local_release_tasks(release: BenchmarkRelease) -> set[str]:
    """Check that this NIKA can serve every task of *release*.

    Checks the split's case count, the scenarios and failures the tasks use,
    their images' licenses, Dev/Test isolation, and the MCP allowlist. Returns
    the scenarios of all splits. Raises ``ReleaseError`` on the first failure.
    """
    from nika.failures.registry import failure_names

    if release.case_count != len(release.cases):
        raise ReleaseError("Internal case_count mismatch")

    split_meta = release.splits.get(release.split) or {}
    declared = int(split_meta.get("case_count") or release.case_count)
    if declared != len(release.cases):
        raise ReleaseError(
            f"Manifest {release.split} case_count {declared} != "
            f"{release.cases_path.name} ({len(release.cases)})"
        )

    scenarios = {row["scenario"] for row in release.cases}
    missing_failures = sorted(_faults(release.cases).difference(failure_names()))
    missing_scenarios = sorted(scenarios.difference(list_all_net_envs()))
    if missing_scenarios:
        raise ReleaseError(f"Missing scenarios: {missing_scenarios}")
    if missing_failures:
        raise ReleaseError(f"Missing failures: {missing_failures}")
    licensed = sorted(
        {
            row["scenario"]
            + (f" ({row['device_profile']})" if row.get("device_profile") else "")
            for row in release.cases
            if row.get("slice") != "vendor_twin"
            and deployment_needs_licensed_images(
                row["scenario"], row.get("device_profile")
            )
        }
    )
    if licensed:
        raise ReleaseError(
            f"Release cases use scenarios that need licensed vendor images: "
            f"{licensed}; releases must only depend on openly available images"
        )

    # The manifest lists images for every split, not only the selected one.
    if "dev" in release.splits and "test" in release.splits:
        other = "test" if release.split == "dev" else "dev"
        peer = load_release_from_dir(release.root, split=other)
        scenarios.update(row["scenario"] for row in peer.cases)
        splits = {release.split: release.cases, other: peer.cases}
        _validate_release_splits(
            splits["dev"],
            splits["test"],
            expected_failures=_benchmark_failures(),
            frozen=True,
        )

    _verify_mcp_policy(release.cases, release.tools)
    return scenarios


def read_git_commit() -> tuple[str | None, bool]:
    """Return ``(commit_sha_or_None, dirty)`` for the repository root."""

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=REPO_ROOT, stderr=subprocess.DEVNULL, text=True
        ).strip()

    try:
        commit = git("rev-parse", "HEAD")
    except (subprocess.CalledProcessError, OSError):
        return None, False
    try:
        dirty = bool(git("status", "--porcelain"))
    except (subprocess.CalledProcessError, OSError):
        dirty = True
    return commit or None, dirty


def load_run_record(result_dir: Path) -> dict[str, Any] | None:
    """Read the saved results record before selecting an engine or using its data."""
    path = result_dir / RUN_CONFIG_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read engine provenance in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid run record in {path}")
    check_schema_version(data.get("schema_version"))
    return data
