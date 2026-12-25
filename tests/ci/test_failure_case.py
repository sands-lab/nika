"""Targeted failure E2E for PR CI: inject, verify, symptom, recover, then close.

``NIKA_CI_FAILURE_CASE`` holds one case dict from ``tests.ci.plan``; without it the test runs ``link_down`` on the case ``select_failure_case`` picks. Locally:

    NIKA_CI_FAILURE=bgp_acl_block uv run pytest tests/ci/test_failure_case.py -q
"""

from __future__ import annotations

import json
import os

import pytest

from tests.ci.failure_cases import cases_from_dict, select_failure_case
from tests.support.failure_e2e import run_failure_cases

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.ci_smoke,
    pytest.mark.usefixtures("docker_daemon"),
]


def _case_dict() -> dict:
    if "NIKA_CI_FAILURE_CASE" in os.environ:
        raw = os.environ["NIKA_CI_FAILURE_CASE"].strip()
        if not raw:
            raise ValueError("NIKA_CI_FAILURE_CASE is set but empty")
        return json.loads(raw)
    failure = os.environ.get("NIKA_CI_FAILURE", "link_down").strip()
    case = select_failure_case(failure)
    if case is None:
        raise ValueError(f"No PR-runnable case for failure {failure!r}")
    return case


_CASE = _case_dict()


@pytest.mark.parametrize("data", [_CASE], ids=[_CASE["id"]])
def test_failure_case(data: dict) -> None:
    stages = run_failure_cases(cases_from_dict(data))
    print(f"{data['id']} stage seconds: {stages}")
