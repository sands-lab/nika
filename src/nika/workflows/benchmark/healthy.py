"""Prepare the healthy session prompt and write its artifacts."""

from __future__ import annotations

from typing import Any

from nika.incident import HEALTHY_FAILURE, diagnosis_prompt


def write_healthy_session_artifacts(session_id: str) -> None:
    """Write healthy ground truth and task description for a deployed session."""
    from nika.failures.rca import healthy_ground_truth
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.net_env.isp.identity import ISP_DEPLOY_KEYS
    from nika.utils.session import Session

    session = Session().load_running_session(session_id=session_id)
    params = dict(getattr(session, "scenario_params", None) or {})
    topo_size = (
        getattr(session, "scenario_topo_size", None) or params.get("topo_size") or ""
    )
    isp_kwargs: dict[str, Any] = {}
    for key in ISP_DEPLOY_KEYS:
        if key in params and params[key] is not None:
            isp_kwargs[key] = params[key]
    net_env = load_offline_net_env(
        str(session.scenario_name),
        str(topo_size or ""),
        **isp_kwargs,
    )
    session.write_gt(healthy_ground_truth().model_dump(mode="json", exclude_none=True))
    session.update_session(
        task_description=diagnosis_prompt(net_env.get_info()),
        failure_names=[HEALTHY_FAILURE],
    )
