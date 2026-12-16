"""Score confirmed Oracle diagnoses for every working case."""

from __future__ import annotations

from functools import cache
from typing import Any

import pytest

from nika.agents.oracle.agent import FaultVerdict, OracleAgent, StepResult
from nika.evaluator.score_status import SCORE_KEYS
from nika.failures.rca import RootCause, canonical_root_causes
from nika.failures.rca.inventory import catalog_resources, load_offline_net_env
from nika.incident import row_failures
from nika.mcp.servers.common.task_server import validate_root_cause_choices
from nika.mcp.submission import fault_candidates
from nika.task import task_definition
from nika.workflows.benchmark.migrate import materialize_case
from nika.workflows.eval.session import build_eval_metrics_payload

pytestmark = pytest.mark.contract

_ENV_KEYS = ("topo", "igp", "bgp_mode", "rpki", "backend", "device_profile")
_ENV_CACHE: dict[tuple[str, ...], Any] = {}


@cache
def _catalog_ids(scenario: str, topo_size: str, env_items: tuple) -> frozenset[str]:
    env = load_offline_net_env(scenario, topo_size, **dict(env_items))
    return frozenset(item.id for item in catalog_resources(env))


def _assert_oracle_submission_scores_one(row: dict) -> None:
    root_causes = materialize_case(task_definition(row), env_cache=_ENV_CACHE)[
        "root_causes"
    ]
    assert root_causes == canonical_root_causes(row.get("root_causes") or [])
    gt = {
        "is_anomaly": bool(root_causes),
        "root_causes": root_causes,
    }

    candidates = [RootCause.model_validate(c) for c in root_causes]
    catalog = frozenset()
    if root_causes:
        env_items = tuple(
            (key, row[key]) for key in _ENV_KEYS if row.get(key) not in (None, "", "-")
        )
        catalog = _catalog_ids(
            row["scenario"], str(row.get("topo_size") or ""), env_items
        )
        # k8s Services/NetworkPolicies enter the catalog only from a live cluster.
        ids = (c.pair_key()[0] for c in candidates)
        catalog |= {rid for rid in ids if rid.startswith("k8s/")}

    # Isolate the submission and grading contract. Live trials confirm evidence.
    agent = OracleAgent.__new__(OracleAgent)
    agent.verdicts = [
        FaultVerdict(
            fault_type=name,
            finding="",
            anomaly=gt["is_anomaly"],
            root_causes=[
                cause.model_dump(include={"resource_id", "fault_type"})
                for cause in candidates
                if cause.fault_type == name
            ],
            steps=[StepResult(1, "", "", {}, True, None, True, 1, "")],
        )
        for name in row_failures(row)
    ]
    submission = agent._submission({"resources": [{"id": rid} for rid in catalog]})
    assert submission is not None
    causes = submission["root_causes"]
    assert bool(causes) == submission["is_anomaly"]
    if causes:
        _, errors = validate_root_cause_choices(
            causes,
            catalog_ids=set(catalog),
            fault_types=set(fault_candidates()),
        )
        assert not errors, errors

    payload, status = build_eval_metrics_payload(
        gt=gt, submission=submission, trace_metrics={}
    )
    assert status == "scored"
    assert {key: payload[key] for key in SCORE_KEYS} == dict.fromkeys(SCORE_KEYS, 1.0)


def test_oracle_submission_scores_one(
    working_cases: list[dict], subtests: pytest.Subtests
) -> None:
    assert working_cases
    for index, row in enumerate(working_cases):
        case_id = f"{index:03d}-{row['scenario']}-{row['failure']}"
        with subtests.test(msg=case_id):
            _assert_oracle_submission_scores_one(row)
