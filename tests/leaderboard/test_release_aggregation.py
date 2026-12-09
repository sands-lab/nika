"""Main task weighting and paired release slice statistics."""

import pytest

from nika.workflows.benchmark.trials import task_id_for_row
from nika.workflows.leaderboard.aggregate import (
    aggregate_trial_results,
    metrics_nearly_equal,
)
from nika.workflows.leaderboard.schema import TrialResult

pytestmark = pytest.mark.contract


def _trial(row, score, index=1):
    key = task_id_for_row(row)
    return TrialResult(
        trial_id=f"{key}__t{index:02}",
        case_key=key,
        trial_index=index,
        scenario=row["scenario"],
        problem=row["problem"],
        outcome="success",
        score_status="scored",
        metrics={"rca_f1": score, "localization_f1": score, "detection_score": score},
    )


def _row(fault="link_down", *, size="s", slice_name="core", profile="frr"):
    row = dict(
        {
            "scenario": "dc_clos",
            "topo_size": size,
            "device_profile": profile,
            "problem": fault,
            "inject": {},
        },
        slice=slice_name,
        router_platform=profile,
    )

    if slice_name == "vendor_twin":
        row["vendor_tier"] = "C"
    return row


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


def test_missing_rca_score_counts_as_zero():
    core = _row()
    trials = [_trial(core, 1, 1), _trial(core, None, 2)]
    result = aggregate_trial_results(
        trials, n_trials_expected=2, task_rows=[core], trials_per_task=2
    )
    assert result.main_score == pytest.approx(0.5)
    assert result.mean_rca_f1 == pytest.approx(0.5)
    assert result.conditional_mean_rca_f1 == pytest.approx(0.5)
    assert aggregate_trial_results(trials, n_trials_expected=2).mean_rca_f1 == 0.5


def test_missing_requested_objective_counts_as_zero():
    core = _row()
    trials = [_trial(core, 1, 1), _trial(core, None, 2)]
    result = aggregate_trial_results(
        trials, n_trials_expected=2, task_rows=[core], trials_per_task=2
    )
    assert result.mean_localization_f1 == pytest.approx(0.5)
    assert result.mean_detection_score == pytest.approx(0.5)
    assert result.conditional_mean_localization_f1 == pytest.approx(0.5)
    assert result.conditional_mean_detection_score == pytest.approx(0.5)

    core["objectives"] = ["detection", "rca"]
    trials = [_trial(core, 1, 1), _trial(core, None, 2)]
    result = aggregate_trial_results(
        trials, n_trials_expected=2, task_rows=[core], trials_per_task=2
    )
    assert result.mean_detection_score == pytest.approx(0.5)
    assert result.mean_localization_f1 == 0
    assert result.conditional_mean_localization_f1 is None


def test_multi_fault_slice_mean_counts_missing_trials_as_zero():
    core = _row()
    combined = _row("link_down+link_flap", slice_name="multi_fault")
    inferred = {**_row("link_down+mtu_mismatch"), "topo_size": "m"}
    inferred.pop("slice")
    result = aggregate_trial_results(
        [_trial(core, 1), _trial(combined, 1), _trial(inferred, 0.5)],
        n_trials_expected=6,
        task_rows=[core, combined, inferred],
        trials_per_task=2,
    )
    assert result.multi_fault_mean_rca_f1 == pytest.approx((0.5 + 0.25) / 2)
    assert result.main_score == pytest.approx((0.5 + 0.5 + 0.25) / 3)
    assert (
        aggregate_trial_results(
            [_trial(core, 1)], n_trials_expected=1, task_rows=[core]
        ).multi_fault_mean_rca_f1
        is None
    )


def test_packages_without_multi_fault_metric_still_compare():
    combined = _row("link_down+link_flap", slice_name="multi_fault")
    expected = aggregate_trial_results(
        [_trial(combined, 1)], n_trials_expected=1, task_rows=[combined]
    )
    older = expected.model_copy(update={"multi_fault_mean_rca_f1": None})
    assert metrics_nearly_equal(expected, older) == []
    wrong = expected.model_copy(update={"multi_fault_mean_rca_f1": 0.0})
    assert any(
        "multi_fault_mean_rca_f1" in issue
        for issue in metrics_nearly_equal(expected, wrong)
    )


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
        base = dict(
            {
                "scenario": "isp_pdh",
                "problem": fault,
                "inject": {"host_name": "n1"},
                "slice": "core",
            }
        )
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
    from types import SimpleNamespace

    from nika.workflows.benchmark.network_identity import validate_vendor_twins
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
    release = SimpleNamespace(version="0.3.0", cases=cases)
    validate_vendor_twins(cases)
    trials = expand_trials(cases, 2)
    assert submission_trials(release, trials, set()) == expand_trials(
        [core, healthy], 2
    )
    partial = {_trial(twin, 1).trial_id}
    coverage = compare_trial_ids(submission_trials(release, trials, partial), partial)
    assert _trial(twin, 1, index=2).trial_id in coverage.missing
    for change in ({"base_task_id": "missing"}, {"topo_size": "m"}):
        with pytest.raises(ValueError, match="base_task_id"):
            validate_vendor_twins([core, {**twin, **change}])


def test_engine_task_metadata_preserves_optional_twin_scores():
    from types import SimpleNamespace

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
    release = SimpleNamespace(version="0.3.0")
    trials = expand_task_trials([task_info(core), task_info(twin)], 1)
    assert submission_trials(release, trials, set()) == trials[:1]
    selected = submission_trials(release, trials, {trials[1].trial_id})
    results = [_trial(core, 1), _trial(twin, 0)]
    engine_scores = aggregate_trial_results(
        results,
        n_trials_expected=2,
        task_rows=aggregation_rows(release, selected),
        trials_per_task=1,
    )
    local_scores = aggregate_trial_results(
        results, n_trials_expected=2, task_rows=[core, twin], trials_per_task=1
    )
    assert engine_scores == local_scores


def test_submitting_one_twin_requires_every_twin_of_that_vendor():
    from types import SimpleNamespace

    from nika.workflows.benchmark.trials import expand_trials
    from nika.workflows.leaderboard.release_check import (
        compare_trial_ids,
        submission_trials,
    )

    cores = [_row(), _row("bgp_acl_block")]
    twins = [
        dict(
            _row(core["problem"], slice_name="vendor_twin", profile=vendor),
            base_task_id=task_id_for_row(core),
        )
        for core in cores
        for vendor in ("sonic", "iosxr")
    ]
    release = SimpleNamespace(version="0.3.0")
    trials = expand_trials([*cores, *twins], 1)
    sonic = [t for t in trials if t.row.get("router_platform") == "sonic"]
    present = {t.trial_id for t in trials[:2]} | {sonic[0].trial_id}
    coverage = compare_trial_ids(submission_trials(release, trials, present), present)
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
    relabeled = good.model_copy(update={"problem": "bgp_acl_block"})
    issues = result_identity_mismatches(expected, [moved, relabeled])
    assert len(issues) == 2
    assert "case_key" in issues[0] and "problem" in issues[1]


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
