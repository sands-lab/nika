"""Targeted failure E2E for PR CI: inject, verify, symptom, recover, then close.

``NIKA_CI_FAILURE_CASE`` holds one case dict from ``tests.ci.plan``; without it the test runs ``link_down`` on the case ``select_failure_case`` picks. Locally:

    NIKA_CI_FAILURE=bgp_acl_block uv run pytest tests/ci/test_failure_case.py -q
"""

from __future__ import annotations

import json
import os
from contextlib import suppress

import pytest

from tests.ci.failure_cases import case_from_dict, select_failure_case
from tests.support.failure_e2e import run_failure_e2e
from tests.support.integration_base import IntegrationTestCase

pytestmark = [pytest.mark.e2e, pytest.mark.ci_smoke]


def _case_dict() -> dict:
    if "NIKA_CI_FAILURE_CASE" in os.environ:
        raw = os.environ["NIKA_CI_FAILURE_CASE"].strip()
        if not raw:
            raise ValueError("NIKA_CI_FAILURE_CASE is set but empty")
        return json.loads(raw)
    problem = os.environ.get("NIKA_CI_FAILURE", "link_down").strip()
    case = select_failure_case(problem)
    if case is None:
        raise ValueError(f"No PR-runnable case for failure {problem!r}")
    return case


_CASE = _case_dict()


@pytest.mark.parametrize("data", [_CASE], ids=[_CASE["id"]])
def test_failure_case(data: dict) -> None:
    import tests.nika.problems.test_failure_e2e as nightly

    case = case_from_dict(data)
    if skip := nightly._skip_reason(case):
        pytest.skip(skip)
    helper = IntegrationTestCase()
    attempts = 2 if case.scenario in {"k8s_lab", "llmd_lab"} else 1
    session_id = None
    for attempt in range(attempts):
        try:
            session_id = helper._start_env(case.scenario, list(case.env_run_args))
            helper._assert_session_ready(session_id, case.scenario)
            break
        except Exception:
            if session_id is not None:
                with suppress(Exception):
                    helper._close_session(session_id)
                session_id = None
            if attempt + 1 >= attempts:
                raise
    try:
        stages: dict[str, float] = {}
        run_failure_e2e(
            case,
            scenario_kwargs=helper._scenario_kwargs(session_id),
            stage_seconds=stages,
        )
        print(f"{data['id']} stage seconds: {stages}")
    finally:
        helper._close_session(session_id)
