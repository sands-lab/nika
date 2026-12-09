"""Resume support for benchmark batch runs by scanning session artifacts."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import quote

from nika.benchmark_engine import stop_recorded_trial
from nika.config import SESSIONS_DIR
from nika.telemetry import telemetry_field
from nika.traffic.profiles import normalize_traffic, traffic_field
from nika.utils.session_index import SessionIndex
from nika.workflows.session.close import close_session


from nika.workflows.benchmark.isp_options import ISP_DEPLOY_KEYS
from nika.workflows.benchmark.multi_fault import row_problems


def _fingerprint_inject(row: dict[str, Any]) -> dict[str, Any]:
    inject = row.get("inject") or {}
    problems = row_problems(row)
    if len(problems) > 1:
        from nika.problems.multi import fault_instance_keys

        nested: dict[str, dict[str, str]] = {}
        # Repeated failures keep one entry per placement, so moving either
        # placement changes the fingerprint.
        for problem in fault_instance_keys(problems):
            piece = inject.get(problem) if isinstance(inject, dict) else {}
            if isinstance(piece, dict):
                nested[problem] = {str(k): str(v) for k, v in sorted(piece.items())}
        return nested
    if isinstance(inject, dict) and any(isinstance(v, dict) for v in inject.values()):
        return {
            str(k): str(v) for k, v in sorted(inject.items()) if not isinstance(v, dict)
        }
    return {str(k): str(v) for k, v in sorted(inject.items())}


def benchmark_row_identity(row: dict[str, Any]) -> dict[str, Any]:
    """Stable identity fields for one catalog/case row (names + deploy params)."""
    from nika.schedule import Schedule

    return {
        "scenario": row["scenario"],
        "problem": row["problem"],
        "problems": row_problems(row),
        "topo_size": row.get("topo_size") or "",
        **{
            key: bool(row.get(key, False)) if key == "rpki" else row.get(key) or ""
            for key in ISP_DEPLOY_KEYS
        },
        # Only when set, so rows without telemetry keep their published identity.
        **({"telemetry": list(row["telemetry"])} if row.get("telemetry") else {}),
        **traffic_field(row.get("traffic")),
        "inject": _fingerprint_inject(row),
        **(
            {
                "schedule": Schedule.model_validate(row["schedule"]).model_dump(
                    mode="json",
                    exclude_none=True,
                    exclude_defaults=True,
                    exclude={"events": {"__all__": {"root_causes"}}},
                )
            }
            if row.get("schedule") is not None
            else {}
        ),
    }


def benchmark_row_fingerprint(row: dict[str, Any]) -> str:
    """Canonical identity string for equality / Dev-Test isolation checks."""
    return json.dumps(
        benchmark_row_identity(row),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def benchmark_option_id(row: dict[str, Any]) -> str:
    """Return a readable, stable identity for one catalog option."""
    identity: list[tuple[str, Any]] = [
        ("scenario", row["scenario"]),
        ("topo_size", row.get("topo_size") or ""),
    ]
    identity.extend((key, row[key]) for key in ISP_DEPLOY_KEYS if key in row)
    if row.get("telemetry"):
        identity.append(("telemetry", ",".join(row["telemetry"])))
    profile = normalize_traffic(row.get("traffic"))
    if profile:
        identity.append(("traffic", profile.label()))
    identity.append(("problem", row["problem"]))
    if row.get("schedule") is not None:
        identity.append(
            (
                "schedule",
                json.dumps(
                    benchmark_row_identity(row)["schedule"],
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        )
    identity.extend(
        (f"inject.{key}", value)
        for key, value in sorted((row.get("inject") or {}).items())
    )

    def component(key: str, value: Any) -> str:
        if value in (None, ""):
            text = "-"
        elif isinstance(value, bool):
            text = str(value).lower()
        else:
            text = str(value)
        return f"{quote(key, safe='-._~')}={quote(text, safe='-._~')}"

    return "__".join(component(key, value) for key, value in identity)


def benchmark_row_from_case(
    *,
    scenario: str,
    problem: str,
    topo_size: str,
    inject_params: dict[str, str],
    topo: str | None = None,
    igp: str | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: str | None = None,
    device_profile: str | None = None,
    telemetry: list[str] | None = None,
    traffic: Any = None,
    problems: list[str] | None = None,
    schedule: dict[str, Any] | None = None,
    release: str | None = None,
) -> dict[str, Any]:
    """The task row a trial deploys.

    ``problems`` lists a multi-fault task's failures. A ``schedule`` is
    normalized for *release*, and its events name the failures when
    ``problems`` is empty.
    """
    row: dict[str, Any] = {
        "scenario": scenario,
        "problem": problem,
        "topo_size": topo_size or "",
        "inject": dict(inject_params),
    }
    if topo:
        row["topo"] = topo
    if igp:
        row["igp"] = igp
    if bgp_mode:
        row["bgp_mode"] = bgp_mode
    if rpki is not None:
        row["rpki"] = bool(rpki)
    if backend:
        row["backend"] = backend
    if device_profile:
        row["device_profile"] = device_profile
    row.update(telemetry_field(telemetry))
    row.update(traffic_field(traffic))
    if schedule is not None:
        from nika.schedule import schedule_for_task

        row["schedule"] = schedule
        row["problems"] = list(
            problems
            or [e["problem"] for e in schedule.get("events", []) if e.get("problem")]
        )
        row["schedule"] = schedule_for_task(row, release).case_value()
    elif problems:
        row["problems"] = problems
    return row


def cleanup_benchmark_session(
    session_id: str | None,
    session_dir: str | Path | None,
) -> bool:
    """Remove a partial or failed benchmark session and any runtime state.

    An engine-owned slot is retained for a later resume if its engine cannot
    close it (including an unreadable ``run.json`` or a missing engine image);
    this returns False in that case so one bad slot does not abort a scan.
    """
    if session_id:
        try:
            stopped = stop_recorded_trial(session_id, session_dir, status="aborted")
        except Exception as stop_error:  # noqa: BLE001 - keep the scan going
            print(
                f"WARNING: retaining trial slot {session_dir}: its recorded "
                f"benchmark engine could not stop session {session_id}: {stop_error}"
            )
            return False
        try:
            if not stopped:
                close_session(
                    session_id=session_id, undeploy=True, session_dir=session_dir
                )
        except (FileNotFoundError, ValueError):
            pass
        except Exception as close_error:  # noqa: BLE001 - keep the run going
            print(
                f"WARNING: could not undeploy stale session {session_id}; "
                f"its lab may be leaked: {close_error}"
            )
        try:
            SessionIndex().purge(session_id)
            runtime_path = Path(SESSIONS_DIR) / f"{session_id}.json"
            if runtime_path.exists():
                runtime_path.unlink()
        except Exception as purge_error:  # noqa: BLE001 - keep the run going
            print(
                f"WARNING: could not purge runtime state for session "
                f"{session_id}: {purge_error}"
            )

    if session_dir:
        path = Path(session_dir)
        if path.exists():
            try:
                shutil.rmtree(path)
            except OSError as rmtree_error:
                print(f"WARNING: could not remove trial slot {path}: {rmtree_error}")
    return True
