"""Case images: a lab image copy saved right after its case's failure injection.

With ``nika.execution.firecracker.case_images``, each failure case is injected once:
restore its lab image, adopt the lab session, verify it, inject the case's
failure (the same ``inject_failure`` path as a trial), then snapshot the VM.
The case image in ``<root>/cases/<key>/`` keeps:

* ``mem.zdiff``: the memory pages that differ from the lab image, compressed
  (``nika.firecracker.memdiff``); restores overlay them on the lab image memory;
* ``vm.state`` and ``disk.img`` (a copy-on-write clone: only changed blocks);
* ``case.json``: the lab image key and the injected session's id.

Trials restore the injected session and verify that the fault still manifests.
The key covers the lab image key and the case row.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nika.firecracker import memdiff
from nika.firecracker.config import firecracker_settings
from nika.firecracker.fib import capture_guest_fib, fib_verification_enabled
from nika.firecracker.image import (
    MEMORY,
    STATE,
    LabImage,
    _clone,
    _key_lock,
    _log,
    _ready,
    ensure_image,
    image_key,
    require_build_space,
    root,
    variant_for_row,
)
from nika.firecracker.vmm import DISK, VSOCK, Firecracker, firecracker_binary

ZDIFF = "mem.zdiff"
CASE_META = "case.json"


@dataclass(frozen=True)
class CaseImage:
    """A ready case image and the lab image its memory diff applies to."""

    key: str
    path: Path
    image: LabImage
    session_id: str
    has_symptom_baseline: bool = False
    fib: dict[str, Any] | None = None


def cases_dir() -> Path:
    return root() / "cases"


def wants_case_image(row: dict[str, Any]) -> bool:
    """Case images require an untimed failure with a single symptom baseline."""
    from nika.incident import is_healthy_case, row_failures

    return (
        row.get("schedule") is None
        and firecracker_settings().case_images
        and not is_healthy_case(row.get("failure"))
        and len(row_failures(row)) == 1
    )


def case_key(row: dict[str, Any]) -> str:
    from nika.task_identity import benchmark_row_fingerprint

    payload = {
        "image": image_key(variant_for_row(row)),
        "case": benchmark_row_fingerprint(row),
        "root_causes": row.get("root_causes"),
        "root_causes_status": row.get("root_causes_status"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


def _ready_case(key: str) -> CaseImage | None:
    path = cases_dir() / key
    try:
        meta = json.loads((path / CASE_META).read_text())
    except FileNotFoundError:
        return None
    image = _ready(meta["image"])
    # Its memory diff applies only to the lab image build it was taken from.
    if image is None or meta.get("image_created") != image.created:
        return None
    return CaseImage(
        key=key,
        path=path,
        image=image,
        session_id=meta["session_id"],
        has_symptom_baseline=meta.get("has_symptom_baseline", False),
        fib=meta.get("fib"),
    )


def ensure_case(row: dict[str, Any]) -> CaseImage:
    """Return the case image of ``row``, building it (and its lab image) if needed."""
    ensure_image(variant_for_row(row))
    key = case_key(row)
    case = _ready_case(key)
    if case is not None:
        return case
    with _key_lock(f"case-{key}"):
        case = _ready_case(key)  # another process may have built it meanwhile
        if case is not None:
            return case
        shutil.rmtree(cases_dir() / key, ignore_errors=True)  # of a rebuilt lab image
        _log(f"[firecracker] building case image {key} for {row['failure']}")
        started = time.monotonic()
        build = cases_dir() / f"{key}.build"
        if build.exists():
            shutil.rmtree(build)  # an interrupted build; we hold its lock
        require_build_space(variant_for_row(row))
        build.mkdir(parents=True)
        try:
            _build_case(build, key, row)
        except BaseException:
            shutil.rmtree(build, ignore_errors=True)
            raise
        os.replace(build, cases_dir() / key)
        _log(
            f"[firecracker] case image {key} ready in {time.monotonic() - started:.0f}s"
        )
        ready = _ready_case(key)
        if ready is None:
            raise RuntimeError(f"Case image {key} missing after build")
        return ready


def _build_case(build: Path, key: str, row: dict[str, Any]) -> None:
    from nika.execution.fault_inject import inject_failure
    from nika.firecracker.trial import TrialLab
    from nika.incident import row_failures
    from nika.remote.client import RemoteClient
    from nika.utils.session_store import SessionStore, capture_registration

    failures = row_failures(row)
    if len(failures) != 1:
        raise ValueError("A case image requires a single fault symptom baseline.")
    (build / "builder.json").write_text(
        json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "row": row})
    )
    session_id = f"case-{key}"
    results = build / "results"
    expected = (
        None
        if row.get("root_causes_status") == "unresolved"
        else row.get("root_causes")
    )
    timings: dict[str, float] = {}
    fib = None
    with TrialLab(variant_for_row(row), trial_key=session_id, owner=str(build)) as lab:
        assert lab.image is not None
        with capture_registration() as mirror:
            lab.attach(
                session_id=session_id,
                result_dir=str(results),
                session_dir=str(results / session_id),
            )
        if mirror.get("session_id") != session_id or not mirror.get("agent_session_id"):
            raise RuntimeError(f"Missing case mirror registration for {session_id}")
        build_error = None
        try:
            started = time.monotonic()
            baseline = RemoteClient().symptom_baseline(session_id, task=row)
            if not baseline.get("ok"):
                raise RuntimeError(f"Healthy symptom baseline failed: {baseline}")
            inject_failure(
                failure_names=failures,
                session_id=session_id,
                param_overrides=dict(row.get("inject") or {}),
                expected_root_causes=expected,
            )
            timings["inject_sec"] = round(time.monotonic() - started, 1)
            started = time.monotonic()
            vm = Firecracker(lab.dir, firecracker_binary())
            if fib_verification_enabled():
                fib = capture_guest_fib(lab.dir / VSOCK, session_id)
            vm.snapshot("case.state", "case.mem")
            timings["snapshot_sec"] = round(time.monotonic() - started, 1)
            started = time.monotonic()
            sizes = memdiff.encode(
                lab.image.path / MEMORY, lab.dir / "case.mem", build / ZDIFF
            )
            timings["encode_sec"] = round(time.monotonic() - started, 1)
            os.replace(lab.dir / "case.state", build / STATE)
            _clone(lab.dir / DISK, build / DISK)
        except BaseException as exc:
            build_error = exc
            raise
        finally:
            # The case key is reusable. Only retire this build's local mirror.
            try:
                SessionStore().delete_session(session_id, expected=mirror)
            except Exception as cleanup_error:
                if build_error is None:
                    raise
                build_error.add_note(f"Could not retire case mirror: {cleanup_error}")
        image = lab.image
    shutil.rmtree(results, ignore_errors=True)
    (build / "builder.json").unlink(missing_ok=True)
    (build / CASE_META).write_text(
        json.dumps(
            {
                "image": image.key,
                "image_created": image.created,
                "session_id": session_id,
                "problem": row.get("failure"),
                "variant": variant_for_row(row),
                "has_symptom_baseline": True,
                **({"fib": fib} if fib is not None else {}),
                "diff_pages": sizes["pages"],
                "diff_bytes": sizes["bytes"],
                **timings,
            }
        )
    )


def build_case_worker(row: dict[str, Any]) -> str:
    """Spawn-process entry: build one case image (trial labs are per process)."""
    return ensure_case(row).key


def list_cases() -> list[dict[str, Any]]:
    from nika.firecracker.image import _builder_alive

    rows = []
    directory = cases_dir()
    if not directory.is_dir():
        return rows
    for path in sorted(directory.iterdir()):
        key = path.name.removesuffix(".build")
        if path.name.endswith(".build"):
            try:
                builder = json.loads((path / "builder.json").read_text())
            except (OSError, ValueError):
                builder = {}
            rows.append(
                {
                    "key": key,
                    "path": path,
                    "ready": False,
                    "building": _builder_alive(builder),
                    "current": False,
                }
            )
            continue
        try:
            meta = json.loads((path / CASE_META).read_text())
        except (OSError, ValueError):
            meta = {}
        image = _ready_case(key)
        rows.append(
            {
                "key": key,
                "path": path,
                "ready": bool(meta),
                "building": False,
                "image": meta.get("image", ""),
                # Usable while its lab image build is the current one.
                "current": image is not None
                and image.image.key == image_key(meta.get("variant", {})),
                "problem": meta.get("problem"),
                "diff_bytes": meta.get("diff_bytes", 0),
            }
        )
    return rows


def delete_case(row: dict[str, Any]) -> None:
    # Lock files stay: another process may hold the one being unlinked.
    shutil.rmtree(row["path"], ignore_errors=True)
