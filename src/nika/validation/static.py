from __future__ import annotations

from pathlib import Path
from typing import Any

from nika.net_env.contract import ValidationContract, ValidationReport
from nika.validation.batfish.service import ensure_batfish_service
from nika.validation.batfish.verifier import BatfishVerifier

STATIC_VALIDATION_FILENAME = "{verifier}-validation.json"
_BATFISH_HOST = "127.0.0.1"
_BATFISH_PORT = 9996


def run_static_validation(
    *,
    net_env: Any,
    contract: ValidationContract,
    artifact_dir: str | Path,
) -> dict[str, ValidationReport]:
    """Run NIKA's built-in static validators when the environment is supported."""
    artifact_root = Path(artifact_dir)
    snapshot = net_env.batfish_snapshot(contract, artifact_root)
    if snapshot is None:
        return {}

    service_error: Exception | None = None
    try:
        ensure_batfish_service(host=_BATFISH_HOST, port=_BATFISH_PORT)
    except Exception as exc:  # noqa: BLE001 - verifier records the failure
        service_error = exc
    verifier = (
        BatfishVerifier(client=_FailedBatfishClient(service_error))
        if service_error is not None
        else BatfishVerifier(host=_BATFISH_HOST, port=_BATFISH_PORT)
    )
    reports = {"batfish": verifier.verify(contract, snapshot)}
    for name, report in reports.items():
        report.write(artifact_root / STATIC_VALIDATION_FILENAME.format(verifier=name))
    return reports


class _FailedBatfishClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def initialize(self, snapshot):
        raise self._error

    def execute(self, question):  # pragma: no cover - initialize always raises
        raise self._error

    def sanity_checks(self):  # pragma: no cover - initialize always raises
        raise self._error
