"""Shared helpers for exporting a host-reachable kubeconfig from k8s labs."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any


def write_host_kubeconfig(
    *,
    controller_machine: Any,
    remote_kubeconfig_path: str,
    runtime_workdir: Path,
    port: int,
    metadata: dict[str, Any],
) -> Path:
    """Fetch controller kubeconfig, rewrite server to localhost:port, update metadata."""
    from Kathara.manager.Kathara import Kathara

    runtime_workdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=runtime_workdir) as tmp_dir:
        Kathara.get_instance().retrieve_files(
            controller_machine, remote_kubeconfig_path, tmp_dir
        )
        raw_path = Path(tmp_dir) / Path(remote_kubeconfig_path).name
        raw = raw_path.read_text(encoding="utf-8")
    patched = raw.replace("127.0.0.1:6443", f"localhost:{port}")
    kubeconfig_path = runtime_workdir / "kubeconfig.yaml"
    fd, staged = tempfile.mkstemp(dir=runtime_workdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(fd, 0o600)
            f.write(patched)
        os.replace(staged, kubeconfig_path)
    finally:
        Path(staged).unlink(missing_ok=True)
    metadata["k8s_controller_port"] = port
    metadata["kubeconfig_path"] = str(kubeconfig_path)
    return kubeconfig_path
