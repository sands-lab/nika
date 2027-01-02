"""Primary metrics are required for every scored, eligible trial."""

import pytest

from nika.workflows.leaderboard.aggregate import aggregate_trial_results
from nika.workflows.leaderboard.schema import TrialResult

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "primary", ["rca_f1", "detection_score", "localization_f1", "fault_type_f1", "gain"]
)
def test_missing_primary_is_not_a_zero(primary):
    trial = TrialResult(
        trial_id="t__t01",
        case_key="t",
        trial_index=1,
        scenario="dc_clos",
        failure="link_down",
        outcome="success",
        score_status="scored",
        metrics={"steps": 1},
    )

    def aggregate(**kwargs):
        return aggregate_trial_results(
            [trial], n_trials_expected=1, primary_metric=primary, **kwargs
        )

    row = {"task_id": "t", "failure": "link_down"}
    for options in ({}, {"task_rows": [row]}):
        with pytest.raises(ValueError, match=f"lacks primary metric '{primary}'"):
            aggregate(**options)
    if primary == "rca_f1":
        assert (
            aggregate(task_rows=[dict(row, objectives=["detection"])]).main_score
            is None
        )
    for bad in (None, float("inf"), float("nan"), True):
        trial.metrics[primary] = bad
        with pytest.raises(ValueError, match="finite"):
            aggregate()
    trial.metrics.clear()
    trial.score_status = "no_submission"
    trial.outcome = "agent_failed"
    scores = aggregate()
    assert (scores.mean_rca_f1 if primary == "rca_f1" else scores.main_score) == 0.0
