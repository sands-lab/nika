import logging
import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ValidationError

from nika.failures.rca import RootCause
from nika.mcp.session_context import get_session_dir
from nika.utils.locks import host_file_lock
from nika.utils.session_artifacts import write_json_atomic

mcp = FastMCP(
    "task_mcp_server",
    instructions=(
        "Task API: call submit() with is_anomaly and root_causes as "
        "[{resource_id, fault_type}, ...] from the frozen diagnosis report, "
        "fault ontology, and resource inventory in the prompt. "
        "If submit is rejected for invalid arguments, fix the arguments and "
        "call submit again. After a final rejection (consecutive reject "
        "limit), stop calling submit."
    ),
)

_REJECT_COUNT_NAME = ".nika_submit_rejects"
logger = logging.getLogger(__name__)


class SubmitRootCause(BaseModel):
    """One catalog diagnosis pair for the submit() tool schema."""

    resource_id: str = Field(
        min_length=1,
        description=(
            "Exact canonical resource inventory id "
            "(e.g. node/pc1, link/pc1:eth0--router1:eth1)."
        ),
    )
    fault_type: str = Field(
        min_length=1,
        description="Exact fault ontology id (e.g. link_down, dhcp_missing_subnet).",
    )


def _submission_catalog() -> tuple[set[str], set[str], str]:
    from nika.mcp.session_context import require_session_id
    from nika.mcp.submission import load_submission_context

    context = load_submission_context(require_session_id())
    resources = {
        str(item.get("id"))
        for item in context.get("resources") or []
        if isinstance(item, dict) and item.get("id")
    }
    return (
        resources,
        {
            str(item.get("id")) if isinstance(item, dict) else str(item)
            for item in context.get("fault_ontology") or []
        },
        str(context["diagnosis_report"]),
    )


def _as_root_cause_dicts(
    root_causes: list[SubmitRootCause] | list[dict] | None,
) -> list[dict]:
    out: list[dict] = []
    for item in root_causes or []:
        if isinstance(item, SubmitRootCause):
            out.append(item.model_dump())
        elif isinstance(item, dict):
            out.append(item)
        else:
            out.append(dict(item))
    return out


def validate_root_cause_choices(
    root_causes: list[dict],
    *,
    catalog_ids: set[str],
    fault_types: set[str],
) -> tuple[list[dict], list[str]]:
    """Return (canonical causes, errors). Empty errors means accepted."""
    parsed: list[dict] = []
    errors: list[str] = []
    for index, raw in enumerate(root_causes):
        if not isinstance(raw, dict):
            errors.append(f"root_causes[{index}]: must be an object")
            continue
        unknown = set(raw) - {"resource", "resource_id", "fault_type"}
        if unknown:
            errors.append(f"root_causes[{index}]: unknown fields {sorted(unknown)!r}")
            continue
        try:
            cause = RootCause.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            errors.append(f"root_causes[{index}]: {exc}")
            continue
        resource_id = cause.resource_id or ""
        if resource_id not in catalog_ids:
            errors.append(
                f"root_causes[{index}]: resource_id {resource_id!r} is not in "
                "the supplied canonical resource inventory."
            )
        if cause.fault_type not in fault_types:
            errors.append(
                f"root_causes[{index}]: fault_type {cause.fault_type!r} is not in "
                "the supplied fault ontology."
            )
        parsed.append({"resource_id": resource_id, "fault_type": cause.fault_type})
    return parsed, errors


def _submit_reject_limit() -> int:
    try:
        from nika.run_config.loader import get_run_config

        return int(get_run_config().agent.submit_reject_limit)
    except Exception:  # noqa: BLE001 - fall back to default limit if run config is unavailable
        return 5


def _reject_count_path(session_dir: str) -> Path:
    return Path(session_dir) / _REJECT_COUNT_NAME


def _load_reject_count(session_dir: str) -> int:
    path = _reject_count_path(session_dir)
    try:
        count = int(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except ValueError as exc:
        raise OSError("Invalid rejection counter") from exc
    if count < 0:
        raise OSError("Invalid rejection counter")
    return count


def _save_reject_count(session_dir: str, count: int) -> None:
    write_json_atomic(_reject_count_path(session_dir), count, indent=None)


def _reject(reason: str, *, session_dir: str) -> list[str]:
    """Record a validation reject; return a final message after the limit."""
    limit = _submit_reject_limit()
    count = _load_reject_count(session_dir) + 1
    _save_reject_count(session_dir, count)
    if limit > 0 and count >= limit:
        return [
            "Submission rejected (final): "
            + reason
            + f" Exceeded consecutive reject limit ({limit}). "
            "Do not call submit again."
        ]
    return ["Submission rejected: " + reason]


@mcp.tool()
def submit(
    is_anomaly: bool,
    root_causes: list[SubmitRootCause] | None = None,
) -> list[str]:
    """Submit the diagnosis as resource_id + fault_type pairs from frozen context.

    Args:
        is_anomaly: Whether an anomaly was detected.
        root_causes: Diagnoses as [{resource_id, fault_type}, ...] selected
            from the prompt's canonical resource inventory and fault ontology.
            Use [] when is_anomaly is false. Each object must include both
            resource_id and fault_type; empty objects are invalid.
    """
    session_dir = get_session_dir()
    try:
        os.makedirs(session_dir, exist_ok=True)
        with host_file_lock(Path(session_dir) / ".nika_submit.lock"):
            return _submit_locked(session_dir, is_anomaly, root_causes)
    except OSError:
        # Host trial paths embed case keys. Never surface them to agents.
        return ["Submission failed."]


def _submit_locked(
    session_dir: str, is_anomaly: bool, root_causes: list[SubmitRootCause] | None
) -> list[str]:
    limit = _submit_reject_limit()
    if limit > 0 and _load_reject_count(session_dir) >= limit:
        # The limit is enforced, not advisory: a valid call after the final
        # reject must not become the canonical submission.
        return [
            "Submission rejected (final): consecutive reject limit "
            f"({limit}) already reached. Do not call submit again."
        ]
    if type(is_anomaly) is not bool:
        return _reject("is_anomaly must be a boolean.", session_dir=session_dir)
    causes = _as_root_cause_dicts(root_causes)
    if not is_anomaly and causes:
        return _reject(
            "healthy/no-fault submissions require root_causes=[].",
            session_dir=session_dir,
        )
    if is_anomaly and not causes:
        return _reject(
            "anomalous submissions require root_causes.",
            session_dir=session_dir,
        )
    catalog_ids, fault_types, diagnosis_report = _submission_catalog()
    if causes:
        parsed, errors = validate_root_cause_choices(
            causes,
            catalog_ids=catalog_ids,
            fault_types=fault_types,
        )
        if errors:
            return _reject(" ".join(errors), session_dir=session_dir)
        keys = [(item["resource_id"], item["fault_type"]) for item in parsed]
        if len(set(keys)) != len(keys):
            return _reject("duplicate root cause pairs.", session_dir=session_dir)
        causes = [
            {"resource_id": resource_id, "fault_type": fault_type}
            for resource_id, fault_type in sorted(keys)
        ]

    submission_dict: dict[str, Any] = {
        "diagnosis_report": diagnosis_report,
        "is_anomaly": is_anomaly,
        "root_causes": causes,
    }
    try:
        write_json_atomic(
            Path(session_dir) / "submission.json", submission_dict, exclusive=True
        )
    except FileExistsError:
        return ["Submission rejected: a canonical submission already exists."]
    try:
        _reject_count_path(session_dir).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not remove submit reject counter in %s: %s", session_dir, exc
        )
    return ["Submission success."]


if __name__ == "__main__":
    mcp.run(transport="stdio")
