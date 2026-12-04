"""Verify the selected healthy Firecracker variants using the Test-main restore checks."""

import argparse
import hashlib
import json
import shlex
import shutil
import subprocess
import time
import os
from pathlib import Path

import nika.runtime  # noqa: F401
from nika.config import REPO_ROOT
from nika.firecracker.base import GUEST_REPO
from nika.firecracker.config import firecracker_root
from nika.firecracker.image import (
    _build,
    _key_lock,
    base_manifest,
    build_space_mib,
    code_fingerprint,
    ensure_image,
    image_key,
    images_dir,
    vm_cpus,
    vm_memory_mib,
)
from nika.firecracker.schedule import hugepage_pool_mib
from nika.firecracker.trial import TrialLab
from nika.firecracker.vmm import VSOCK, guest_exec, kill_pid_file
from nika.remote.workflows import _client
from nika.run_config.loader import get_run_config
from nika.utils.session_artifacts import write_json_atomic
from nika.workflows.session.close import close_session


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("plan", type=Path)
parser.add_argument("receipts", type=Path)
parser.add_argument("--exclude-vendor", action="append", default=[])
parser.add_argument("--disk-reserve-gib", type=int, default=24)
parser.add_argument("--reuse-base-id")
args = parser.parse_args()

commit = subprocess.check_output(
    ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
).strip()
assert commit == "612dfa49d29e86e74d9e9775fa16799630730179"
assert not subprocess.check_output(
    ["git", "status", "--porcelain"], cwd=REPO_ROOT, text=True
).strip()
fingerprint = code_fingerprint()
assert fingerprint == "4ae95c2315882b3f"
firecracker = get_run_config().nika.execution.firecracker
assert firecracker.case_images is False
if args.reuse_base_id:
    retained_base = base_manifest()
    assert retained_base["id"] == args.reuse_base_id
    assert all(
        (firecracker_root() / "base" / retained_base[name]).is_file()
        for name in ("rootfs", "kernel", "initrd")
    )
# Save the normal verification RPC response in each receipt.
firecracker.verify_after_restore = False
files = [
    "src/nika/service/packet_capture/capture_backend.py",
    "src/nika/service/pingmesh/baseline.py",
    "src/nika/service/pingmesh/recorded.py",
    "src/nika/workflows/env/start.py",
    "src/nika/workflows/failure/inject.py",
    "src/nika/workflows/schedule.py",
    "src/nika/telemetry/__init__.py",
    "src/nika/mcp/gateway/lifecycle.py",
]
expected_hashes = {
    path: hashlib.sha256((REPO_ROOT / path).read_bytes()).hexdigest() for path in files
}
args.receipts.mkdir(parents=True, exist_ok=True)

failures = 0
for row in sorted(
    json.loads(args.plan.read_text()),
    key=lambda row: vm_memory_mib(row["variant"]),
    reverse=True,
):
    variant = row["variant"]
    if variant.get("device_profile", "frr") in args.exclude_vendor:
        continue
    key = image_key(variant)
    success = args.receipts / f"{key}.json"
    if success.exists():
        continue
    receipt = {
        **row,
        "key": key,
        "commit": commit,
        "guest_source_fingerprint": fingerprint,
    }
    receipt["vcpus"] = vm_cpus(variant)
    receipt["memory_mib"] = vm_memory_mib(variant)
    if args.reuse_base_id:
        receipt["retained_base_id"] = args.reuse_base_id
    sid = f"conext-wp4-{key}"
    with Path("/proc/meminfo").open() as meminfo:
        available_kib = next(
            int(line.split()[1]) for line in meminfo if line.startswith("MemAvailable:")
        )
    while available_kib < 16 * 1024**2:
        print(f"Waiting for 16 GiB host memory before {sid}", flush=True)
        time.sleep(30)
        with Path("/proc/meminfo").open() as meminfo:
            available_kib = next(
                int(line.split()[1])
                for line in meminfo
                if line.startswith("MemAvailable:")
            )
    print(f"Build and restore {sid} {variant}", flush=True)
    try:
        if variant.get("device_profile") == "iosxr":
            assert subprocess.run(["pgrep", "-x", "firecracker"]).returncode == 1, (
                "IOS XR requires exclusive VMM capacity"
            )
        pool = hugepage_pool_mib()
        assert pool is not None and pool >= receipt["memory_mib"], (
            f"Only {pool} MiB usable HugePages for a {receipt['memory_mib']} MiB VM"
        )
        image_path = firecracker_root() / "images" / key / "meta.json"
        headroom_mib = max(
            8 * 1024,
            args.disk_reserve_gib * 1024
            + (0 if image_path.is_file() else build_space_mib(variant)),
        )
        free_bytes = min(
            shutil.disk_usage("/").free, shutil.disk_usage(firecracker_root()).free
        )
        assert free_bytes >= headroom_mib * 2**20, (
            f"Need {headroom_mib} MiB free on both the host and snapshot filesystems"
        )
        if args.reuse_base_id and not image_path.is_file():
            with _key_lock(key):
                if not image_path.is_file():
                    build = images_dir() / f"{key}.build"
                    try:
                        _build(build, key, variant)
                    finally:
                        kill_pid_file(build / "firecracker.pid")
                    (build / "firecracker.pid").unlink(missing_ok=True)
                    os.replace(build, images_dir() / key)
        ensure_image(variant)
        with TrialLab(variant, trial_key=sid, owner=str(args.receipts)) as lab:
            try:
                lab.attach(
                    session_id=sid, result_dir=str(args.receipts / "sessions" / sid)
                )
                result = _client().verify_session(sid, initial_baseline=True)
                receipt["verification"] = result
                checks = result.get("checks") or {}
                assert result.get("ready") is True and checks, result
                assert all(
                    value is True
                    for name, value in checks.items()
                    if not name.startswith("pingmesh_")
                ), result
                assert checks.get("pingmesh_readiness") is True, result
                latency = (
                    result.get("pingmesh", {}).get("summary", {}).get("latency_status")
                )
                assert latency in {"verified", "unverified", "not_applicable"}, result
                if latency == "unverified":
                    assert (
                        result["verified"] is False
                        and checks["pingmesh_latency"] is None
                    ), result
                session_dir = _client().get_session(sid)["session_dir"]
                code = (
                    "import hashlib,json; from pathlib import Path; "
                    f"root=Path({GUEST_REPO!r}); "
                    f"hashes={{p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in {files!r}}}; "
                    f"window=json.loads((Path({session_dir!r})/'pingmesh-latency-window.json').read_text()); "
                    "print(json.dumps({'hashes':hashes,'window':window}))"
                )
                guest = json.loads(
                    guest_exec(
                        lab.dir / VSOCK,
                        f"cd {shlex.quote(GUEST_REPO)} && .venv/bin/python -c {shlex.quote(code)}",
                        timeout=30,
                    )
                )
                assert (
                    guest["hashes"] == expected_hashes
                    and guest["window"]["frozen_at"] is None
                ), guest
                pid = (lab.dir / "firecracker.pid").read_text().strip()
                threads = [
                    path
                    for path in Path(f"/proc/{pid}/task").iterdir()
                    if (path / "comm").read_text().startswith("fc_vcpu")
                ]
                assert len(threads) == receipt["vcpus"], threads
                receipt["healthy_window"] = guest["window"]
                receipt["restore_timings"] = lab.timings
            finally:
                if (args.receipts / "sessions" / sid).exists():
                    close_session(session_id=sid, undeploy=False, status="finished")
        assert not lab.dir.exists(), lab.dir
    except Exception as exc:
        failures += 1
        receipt["error"] = f"{type(exc).__name__}: {exc}"
        sequence = len(list(args.receipts.glob(f"{key}.failed-*.json"))) + 1
        write_json_atomic(args.receipts / f"{key}.failed-{sequence}.json", receipt)
        print(f"Failed {sid}: {receipt['error']}", flush=True)
    else:
        write_json_atomic(success, receipt)
        print(f"Passed {sid}", flush=True)

raise SystemExit(bool(failures))
