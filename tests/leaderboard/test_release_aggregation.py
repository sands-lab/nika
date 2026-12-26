"""Main task weighting and paired release slice statistics."""

import json

import pytest

from nika.task_identity import task_id_for_row
from nika.workflows.leaderboard.aggregate import (
    aggregate_trial_results,
    metrics_nearly_equal,
)
from nika.workflows.leaderboard.schema import TrialResult
from nika.workflows.leaderboard.trial_results import trial_result_from_dir

pytestmark = pytest.mark.contract


def _trial(row, score, index=1):
    key = task_id_for_row(row)
    return TrialResult(
        trial_id=f"{key}__t{index:02}",
        case_key=key,
        trial_index=index,
        scenario=row["scenario"],
        failure=row["failure"],
        outcome="success",
        score_status="scored",
        metrics={"rca_f1": score, "localization_f1": score, "detection_score": score},
    )


def _row(fault="link_down", *, size="s", slice_name="core", profile="frr"):
    row = {
        "scenario": "dc_clos",
        "topo_size": size,
        "device_profile": profile,
        "failure": fault,
        "inject": {},
        "slice": slice_name,
        "router_platform": profile,
    }

    if slice_name == "vendor_twin":
        row["vendor_tier"] = "C"
    return row


@pytest.mark.parametrize("auxiliary", [None, -1])
def test_interrupted_status_write_preserves_signed_engine_grade(tmp_path, auxiliary):
    (tmp_path / "run.json").write_text('{"outcome":"success","scoring_id":"utility"}')
    for name in ("submission.json", "ground_truth.json"):
        (tmp_path / name).write_text('{"root_causes":[]}')
    metrics = {"gain": -4, "rca_f1": auxiliary}
    (tmp_path / "eval_metrics.json").write_text(json.dumps(metrics))
    trial = trial_result_from_dir(
        trial_id="task__t01",
        case_key="task",
        trial_index=1,
        scenario="dc_clos",
        failure="healthy",
        session_dir=tmp_path,
        scoring_id="utility",
    )
    assert trial.score_status == "scored"
    assert trial.metrics == metrics
    result = aggregate_trial_results(
        [trial], n_trials_expected=1, primary_metric="gain"
    )
    assert result.main_score == -4


def test_interrupted_trial_without_a_grade_needs_no_rubric(tmp_path):
    (tmp_path / "run.json").write_text('{"outcome":"agent_failed"}')
    (tmp_path / "ground_truth.json").write_text('{"root_causes":[]}')
    trial = trial_result_from_dir(
        trial_id="task__t01",
        case_key="task",
        trial_index=1,
        scenario="dc_clos",
        failure="healthy",
        session_dir=tmp_path,
        scoring_id="utility",
    )
    assert trial.score_status == "no_submission" and not trial.metrics


def test_expected_release_tasks_and_trials_receive_zero_when_missing():
    core, healthy = _row(), _row("healthy", slice_name="healthy")
    result = aggregate_trial_results(
        [_trial(core, 1)],
        n_trials_expected=6,
        task_rows=[core, healthy],
        trials_per_task=3,
    )
    assert result.main_score == pytest.approx(1 / 6)
    assert result.healthy_false_positive_rate is None


def test_missing_requested_objective_counts_as_zero():
    core = _row()
    # A scored trial missing the required primary metric fails validation.
    with pytest.raises(ValueError, match="lacks primary metric 'rca_f1'"):
        aggregate_trial_results(
            [_trial(core, 1, 1), _trial(core, None, 2)],
            n_trials_expected=2,
            task_rows=[core],
            trials_per_task=2,
        )
    # Missing non-primary requested objectives count as zero on scored trials.
    partial = _trial(core, 0, 2).model_copy(
        update={
            "metrics": {"rca_f1": 0, "localization_f1": None, "detection_score": None}
        }
    )
    trials = [_trial(core, 1, 1), partial]
    result = aggregate_trial_results(
        trials, n_trials_expected=2, task_rows=[core], trials_per_task=2
    )
    assert result.main_score == pytest.approx(0.5)
    assert result.mean_rca_f1 == pytest.approx(0.5)
    assert result.conditional_mean_rca_f1 == pytest.approx(0.5)
    assert aggregate_trial_results(trials, n_trials_expected=2).mean_rca_f1 == 0.5
    assert result.mean_localization_f1 == pytest.approx(0.5)
    assert result.mean_detection_score == pytest.approx(0.5)
    assert result.conditional_mean_localization_f1 == pytest.approx(0.5)
    assert result.conditional_mean_detection_score == pytest.approx(0.5)

    core["objectives"] = ["detection", "rca"]
    trials = [_trial(core, 1, 1), partial]
    result = aggregate_trial_results(
        trials, n_trials_expected=2, task_rows=[core], trials_per_task=2
    )
    assert result.mean_detection_score == pytest.approx(0.5)
    assert result.mean_localization_f1 == 0
    assert result.conditional_mean_localization_f1 is None


@pytest.mark.parametrize("tier", ["A", "C"])
def test_vendor_ci_clusters_by_fault_and_averages_trials_first(tier):
    rows, trials = [], []
    vendors = (
        ("iosxr", "routeros", "sonic", "nokia_srlinux") if tier == "A" else ("sonic",)
    )
    for fault, base_score, vendor_score in (
        ("bgp_acl_block", 1, 0),
        ("bgp_asn_misconfig", 0, 1),
    ):
        base = {
            "scenario": "isp_pdh",
            "failure": fault,
            "inject": {"host_name": "n1"},
            "slice": "core",
        }
        rows.append(base)
        trials.extend(_trial(base, base_score, i) for i in (1, 2, 3))
        for vendor in vendors:
            twin = dict(
                {**base, "device_profile": vendor},
                slice="vendor_twin",
                router_platform=vendor,
            )
            twin["base_task_id"] = task_id_for_row(base)
            twin["vendor_tier"] = tier
            rows.append(twin)
            trials.extend(_trial(twin, vendor_score, i) for i in (1, 2, 3))
    result = aggregate_trial_results(
        trials, n_trials_expected=len(trials), task_rows=rows, trials_per_task=3
    )
    delta = result.vendor_deltas[tier]["sonic"]
    assert delta["delta"] == 0
    assert delta["n_pairs"] == delta["n_fault_clusters"] == 2
    assert delta["ci95"][0] < 0 < delta["ci95"][1]
    assert set(result.vendor_deltas) == {tier}
    if tier == "A":
        pooled = result.vendor_deltas["A"]["all_vendors"]
        assert pooled["delta"] == delta["delta"]
        assert pooled["n_pairs"] == 8
        assert pooled["n_fault_clusters"] == 2
        # Reusing four vendor deltas does not multiply independent information.
        assert pooled["ci95"] == pytest.approx(delta["ci95"])


@pytest.mark.parametrize("field", ["mean_rca_f1", "case_consistency"])
def test_comparison_rejects_nonfinite_scores(field):
    expected = aggregate_trial_results([], n_trials_expected=0)
    actual = expected.model_copy(update={field: float("nan")})
    assert any(field in issue for issue in metrics_nearly_equal(expected, actual))


def test_optional_twin_requires_matching_main_task_and_complete_trial_set():

    from nika.release.network_identity import validate_vendor_twins
    from nika.workflows.benchmark.trials import expand_trials
    from nika.workflows.leaderboard.release_check import (
        compare_trial_ids,
        submission_trials,
    )

    core, healthy = _row(), _row("healthy", slice_name="healthy")
    twin = dict(
        _row(slice_name="vendor_twin", profile="sonic"),
        base_task_id=task_id_for_row(core),
    )
    cases = [core, healthy, twin]
    validate_vendor_twins(cases)
    trials = expand_trials(cases, 2)
    assert submission_trials(trials, set()) == expand_trials([core, healthy], 2)
    partial = {_trial(twin, 1).trial_id}
    coverage = compare_trial_ids(submission_trials(trials, partial), partial)
    assert _trial(twin, 1, index=2).trial_id in coverage.missing
    for change in ({"base_task_id": "missing"}, {"topo_size": "m"}):
        with pytest.raises(ValueError, match="base_task_id"):
            validate_vendor_twins([core, {**twin, **change}])


def test_engine_task_metadata_preserves_optional_twin_scores():
    from nika.benchmark_engine.tasks import task_info
    from nika.workflows.benchmark.trials import expand_task_trials
    from nika.workflows.leaderboard.release_check import (
        aggregation_rows,
        submission_trials,
    )

    core = _row()
    twin = dict(
        _row(slice_name="vendor_twin", profile="sonic"),
        base_task_id=task_id_for_row(core),
    )
    trials = expand_task_trials([task_info(core), task_info(twin)], 1)
    assert submission_trials(trials, set()) == trials[:1]
    selected = submission_trials(trials, {trials[1].trial_id})
    results = [_trial(core, 1), _trial(twin, 0)]
    engine_scores = aggregate_trial_results(
        results,
        n_trials_expected=2,
        task_rows=aggregation_rows({"aggregation": "task"}, selected),
        trials_per_task=1,
    )
    local_scores = aggregate_trial_results(
        results, n_trials_expected=2, task_rows=[core, twin], trials_per_task=1
    )
    assert engine_scores == local_scores


def test_submitting_one_twin_requires_every_twin_of_that_vendor():

    from nika.workflows.benchmark.trials import expand_trials
    from nika.workflows.leaderboard.release_check import (
        compare_trial_ids,
        submission_trials,
    )

    cores = [_row(), _row("bgp_acl_block")]
    twins = [
        dict(
            _row(core["failure"], slice_name="vendor_twin", profile=vendor),
            base_task_id=task_id_for_row(core),
        )
        for core in cores
        for vendor in ("sonic", "iosxr")
    ]
    trials = expand_trials([*cores, *twins], 1)
    sonic = [t for t in trials if t.row.get("router_platform") == "sonic"]
    present = {t.trial_id for t in trials[:2]} | {sonic[0].trial_id}
    coverage = compare_trial_ids(submission_trials(trials, present), present)
    # The omitted SONiC twin is missing; iOS XR twins stay optional.
    assert coverage.missing == [sonic[1].trial_id]


def test_result_identity_must_match_release_trial():
    from nika.workflows.benchmark.trials import expand_trials
    from nika.workflows.leaderboard.release_check import result_identity_mismatches

    core, other = _row(), _row("bgp_acl_block")
    expected = expand_trials([core, other], 1)
    good = _trial(core, 1)
    assert result_identity_mismatches(expected, [good]) == []
    moved = good.model_copy(update={"case_key": task_id_for_row(other)})
    relabeled = good.model_copy(update={"failure": "bgp_acl_block"})
    issues = result_identity_mismatches(expected, [moved, relabeled])
    assert len(issues) == 2
    assert "case_key" in issues[0] and "problem" in issues[1]
    payload = good.model_dump(mode="json")
    assert payload["problem"] == "link_down" and "failure" not in payload
    assert TrialResult.model_validate(payload) == good


def test_vendor_deltas_compare_within_float_tolerance():
    expected = aggregate_trial_results([], n_trials_expected=0)
    expected.vendor_deltas = {"C": {"sonic": {"delta": 0.1, "ci95": [-0.2, 0.4]}}}
    close = expected.model_copy(
        update={
            "vendor_deltas": {
                "C": {"sonic": {"delta": 0.1, "ci95": [-0.2 + 1e-12, 0.4]}}
            }
        }
    )
    far = expected.model_copy(
        update={"vendor_deltas": {"C": {"sonic": {"delta": 0.1, "ci95": [-0.3, 0.4]}}}}
    )
    assert metrics_nearly_equal(expected, close) == []
    assert any(
        "vendor_deltas" in issue for issue in metrics_nearly_equal(expected, far)
    )
