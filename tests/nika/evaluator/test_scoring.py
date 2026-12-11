from __future__ import annotations

import json

import pytest

from nika.audit.regrade import regrade_trial
from nika.audit.trace import load_trial
from nika.evaluator.scoring import score_rca, score_rca_for_release, score_rca_v2
from nika.problems.rca import (
    healthy_ground_truth,
    interface_resource,
    link_resource,
    node_resource,
)
from nika.problems.rca import RootCause
from nika.workflows.eval.session import generic_eval, grade_trial

pytestmark = pytest.mark.unit

_LINK = "pc1:eth0--router1:eth0"
_LINK_OTHER = "pc2:eth0--router2:eth0"


@pytest.mark.parametrize(
    ("release", "fault_type_f1"),
    [
        ("0.1.0", 1.0),
        ("0.2.0", 1.0),
        ("0.3.0", 0.6667),
        ("0.3.1", 0.6667),
        ("candidate", 0.6667),
        (None, 0.6667),
    ],
)
def test_trial_grade_and_audit_use_the_release_scorer(tmp_path, release, fault_type_f1):
    truth = RootCause(resource=node_resource("r1"), fault_type="link_down")
    extra = RootCause(resource=node_resource("r2"), fault_type="link_down")
    metadata = {"benchmark_version": release} if release else {}
    for name, payload in (
        ("ground_truth", _gt(truth)),
        ("submission", {**_sub(truth, extra), "is_anomaly": True}),
        ("run", metadata),
        ("eval_metrics", {"fault_type_f1": fault_type_f1}),
    ):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload))

    scores = grade_trial(tmp_path, release=release)
    assert scores.status == "scored"
    assert scores.metrics["fault_type_f1"] == fault_type_f1
    trial = load_trial(tmp_path)
    assert regrade_trial(trial) == []
    trial.ground_truth.update(metadata)
    trial.run.clear()
    assert regrade_trial(trial) == []
    (tmp_path / "ground_truth.json").write_text(json.dumps(trial.ground_truth))
    (tmp_path / "run.json").unlink()
    assert grade_trial(tmp_path).metrics["fault_type_f1"] == fault_type_f1


def _gt(*causes: RootCause) -> dict:
    return {
        "schema_version": 3,
        "is_anomaly": True,
        "root_causes": [c.model_dump(mode="json") for c in causes],
    }


def _sub(*causes: RootCause) -> dict:
    return {"root_causes": [c.model_dump(mode="json") for c in causes]}


class ScoringTest:
    def test_v2_resource_id_submit(self) -> None:
        truth = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        scores = score_rca_v2(
            {
                "root_causes": [
                    {"resource_id": f"link/{_LINK}", "fault_type": "link_down"}
                ]
            },
            _gt(truth),
        )
        assert scores["rca_f1"] == 1.0
        cause = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        scores = score_rca_v2(_sub(cause), _gt(cause))
        assert scores["rca_f1"] == 1.0

    def test_v2_extra_prediction(self) -> None:
        truth = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        extra = RootCause(resource=node_resource("r1"), fault_type="host_missing_ip")
        scores = score_rca_v2(_sub(truth, extra), _gt(truth))
        assert scores["rca_recall"] == 1.0
        assert scores["rca_precision"] == 0.5
        assert scores["rca_f1"] == 0.6667

    def test_v2_missing_prediction(self) -> None:
        a = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        b = RootCause(resource=node_resource("r1"), fault_type="host_missing_ip")
        scores = score_rca_v2(_sub(a), _gt(a, b))
        assert scores["rca_precision"] == 1.0
        assert scores["rca_recall"] == 0.5

    def test_resource_right_type_wrong(self) -> None:
        truth = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        pred = RootCause(resource=link_resource(_LINK), fault_type="link_flap")
        scores = score_rca_v2(_sub(pred), _gt(truth))
        assert scores["rca_f1"] == 0.0
        assert scores["localization_f1"] == 1.0
        assert scores["fault_type_f1"] == 0.0

    def test_type_right_resource_wrong(self) -> None:
        truth = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        pred = RootCause(resource=link_resource(_LINK_OTHER), fault_type="link_down")
        scores = score_rca_v2(_sub(pred), _gt(truth))
        assert scores["rca_f1"] == 0.0
        assert scores["localization_f1"] == 0.0
        assert scores["fault_type_f1"] == 1.0

    def test_type_spraying_counts_distinct_resource_type_pairs(self) -> None:
        truth = RootCause(resource=node_resource("r1"), fault_type="frr_service_down")
        extra = RootCause(resource=node_resource("r2"), fault_type="frr_service_down")
        third = RootCause(resource=node_resource("r3"), fault_type="frr_service_down")
        scores = score_rca(_sub(truth, truth, extra, third), _gt(truth, truth))
        assert scores["fault_type_precision"] == 0.3333
        assert scores["fault_type_recall"] == 1.0
        assert scores["fault_type_f1"] == scores["rca_f1"] == 0.5

    def test_same_type_on_multiple_faulty_resources_needs_each_resource(self) -> None:
        a = RootCause(resource=node_resource("r1"), fault_type="frr_service_down")
        b = RootCause(resource=node_resource("r2"), fault_type="frr_service_down")
        scores = score_rca(_sub(a), _gt(a, b))
        assert scores["fault_type_precision"] == 1.0
        assert scores["fault_type_recall"] == 0.5
        assert scores["fault_type_f1"] == 0.6667

    @pytest.mark.parametrize(("is_anomaly", "expected"), [(False, 1.0), (True, 0.0)])
    def test_healthy_empty_sets_need_healthy_verdict(
        self, is_anomaly: bool, expected: float
    ) -> None:
        gt = healthy_ground_truth().model_dump(mode="json")
        scores = score_rca_v2({"is_anomaly": is_anomaly, "root_causes": []}, gt)
        assert scores["rca_f1"] == expected
        assert scores["localization_f1"] == expected
        assert scores["fault_type_f1"] == expected

    @pytest.mark.parametrize(
        "score", [score_rca, score_rca_v2], ids=["distinct-pairs", "legacy"]
    )
    @pytest.mark.parametrize(
        ("truth", "pred"),
        [
            (link_resource(_LINK), interface_resource("router1", "eth0")),
            (node_resource("router1"), interface_resource("router1", "eth2")),
        ],
        ids=["link-endpoint", "node-interface"],
    )
    def test_interface_inside_gt_resource_matches(self, score, truth, pred) -> None:
        gt_cause = RootCause(resource=truth, fault_type="link_down")
        scores = score(
            _sub(RootCause(resource=pred, fault_type="link_down")), _gt(gt_cause)
        )
        assert scores["rca_f1"] == 1.0
        assert scores["localization_f1"] == 1.0

    @pytest.mark.parametrize(
        "score", [score_rca, score_rca_v2], ids=["distinct-pairs", "legacy"]
    )
    def test_containment_is_one_to_one_and_directional(self, score) -> None:
        truth = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        both_ends = _sub(
            RootCause(
                resource=interface_resource("pc1", "eth0"), fault_type="link_down"
            ),
            RootCause(
                resource=interface_resource("router1", "eth0"), fault_type="link_down"
            ),
        )
        scores = score(both_ends, _gt(truth))
        assert scores["rca_precision"] == 0.5 and scores["rca_recall"] == 1.0
        # Not an endpoint of the link.
        off_link = _sub(
            RootCause(
                resource=interface_resource("pc1", "eth1"), fault_type="link_down"
            )
        )
        assert score(off_link, _gt(truth))["localization_f1"] == 0.0
        # A coarser prediction does not match a finer ground truth.
        iface_truth = RootCause(
            resource=interface_resource("router1", "eth0"), fault_type="link_down"
        )
        coarse = _sub(
            RootCause(resource=node_resource("router1"), fault_type="link_down")
        )
        assert score(coarse, _gt(iface_truth))["localization_f1"] == 0.0

    def test_fault_type_requires_exact_id_even_for_registry_alias(self) -> None:
        resource = node_resource("r1")
        truth = RootCause(resource=resource, fault_type="routing_service_down")
        alias = RootCause(resource=resource, fault_type="frr_service_down")
        scores = score_rca(_sub(alias), _gt(truth))
        assert scores["rca_f1"] == scores["fault_type_f1"] == 0.0
        assert scores["localization_f1"] == 1.0

    @pytest.mark.parametrize("explicit_groups", [False, True], ids=["flat", "explicit"])
    def test_two_occurrences_of_same_any_fault(self, explicit_groups) -> None:
        a, b, c, d = [
            RootCause(
                resource=node_resource(node), fault_type="bgp_max_prefix_exceeded"
            )
            for node in ("r1", "r2", "r3", "r4")
        ]
        truth = _gt(a, b, c, d)
        if explicit_groups:
            truth = _gt(a, c, d, b)
            for entry, group_id in zip(
                truth["root_causes"],
                ("first", "second", "second", "first"),
                strict=True,
            ):
                entry["group_id"] = group_id

        for submission, expected in (
            (_sub(a), 0.5),
            (_sub(a, b), 0.5),
            (_sub(b, c), 1.0),
            (_sub(a, d), 1.0),
        ):
            scores = score_rca(submission, truth)
            assert scores["rca_recall"] == scores["localization_recall"] == expected
        scores = score_rca(_sub(a, b, c, d), truth)
        for metric in ("rca", "localization", "fault_type"):
            assert scores[f"{metric}_precision"] == 0.5
            assert scores[f"{metric}_recall"] == 1.0

    def test_overlapping_groups_need_distinct_predictions(self) -> None:
        a, shared, c = [
            RootCause(
                resource=node_resource(name), fault_type="bgp_max_prefix_exceeded"
            )
            for name in ("a", "b", "c")
        ]
        truth = _gt(a, shared, shared, c)
        for entry, group_id in zip(
            truth["root_causes"], ("first", "first", "second", "second"), strict=True
        ):
            entry["group_id"] = group_id

        scores = score_rca(_sub(shared), truth)
        assert scores["rca_recall"] == scores["localization_recall"] == 0.5
        scores = score_rca(_sub(shared, a), truth)
        assert scores["rca_f1"] == scores["localization_f1"] == 1.0

    def test_generic_eval_uses_resource_pairs(self) -> None:
        cause = RootCause(resource=link_resource(_LINK), fault_type="link_down")
        gt = {
            "schema_version": 3,
            "is_anomaly": True,
            "root_causes": [cause.model_dump(mode="json", exclude_none=True)],
        }
        submission = {
            "is_anomaly": True,
            "root_causes": [cause.model_dump(mode="json", exclude_none=True)],
        }
        payload = generic_eval(gt, submission)
        assert payload["rca_f1"] == 1.0
        assert payload["localization_f1"] == 1.0

    def test_distributed_fault_accepts_either_participating_node(self) -> None:
        truth = _gt(
            *(
                RootCause(
                    resource=node_resource(name), fault_type="bgp_max_prefix_exceeded"
                )
                for name in ("receiver", "peer")
            )
        )
        for names in (("receiver",), ("peer",), ("receiver", "peer")):
            submitted = _sub(
                *(
                    RootCause(
                        resource=node_resource(name),
                        fault_type="bgp_max_prefix_exceeded",
                    )
                    for name in names
                )
            )
            scores = score_rca_v2(submitted, truth)
            assert scores["rca_f1"] == 1.0
            assert scores["localization_f1"] == 1.0
        wrong = _sub(
            RootCause(
                resource=node_resource("unrelated"),
                fault_type="bgp_max_prefix_exceeded",
            )
        )
        assert score_rca_v2(wrong, truth)["rca_f1"] == 0.0

    def test_distributed_location_overlaps_another_fault(self) -> None:
        max_prefix = "bgp_max_prefix_exceeded"
        truth = _gt(
            RootCause(resource=node_resource("a"), fault_type=max_prefix),
            RootCause(resource=node_resource("b"), fault_type=max_prefix),
            RootCause(resource=node_resource("b"), fault_type="routing_service_down"),
        )
        submitted = _sub(
            RootCause(resource=node_resource("a"), fault_type=max_prefix),
            RootCause(resource=node_resource("b"), fault_type="routing_service_down"),
        )
        scores = score_rca_v2(submitted, truth)
        assert scores["rca_f1"] == scores["localization_f1"] == 1.0
        submitted["root_causes"][1]["resource"] = node_resource("a").model_dump()
        assert score_rca_v2(submitted, truth)["rca_f1"] < 1.0

    def test_published_releases_keep_packet_corruption_endpoints_apart(self) -> None:
        node = node_resource("r1")
        fault = "device_forwarding_packet_corruption"
        truth = _gt(RootCause(resource=node, fault_type=fault))
        submitted = _sub(
            RootCause(resource=interface_resource("r1", "eth5"), fault_type=fault),
            RootCause(resource=node, fault_type=fault),
        )
        for release in ("0.1.0", "0.2.0"):
            scores = score_rca_for_release(submitted, truth, release=release)
            assert scores["rca_precision"] == scores["localization_precision"] == 0.5

    def test_legacy_flow_rule_loop_scores_the_published_label(self) -> None:
        published = RootCause(resource=node_resource("a"), fault_type="flow_rule_loop")
        peer = RootCause(resource=node_resource("b"), fault_type="flow_rule_loop")
        truth = _gt(published)
        assert score_rca_v2(_sub(published), truth)["rca_f1"] == 1.0
        assert score_rca_v2(_sub(peer), truth)["rca_f1"] == 0.0
