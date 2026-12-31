from types import SimpleNamespace

import pytest

from nika.net_env.enterprise_branch import symptom_probes
from nika.net_env.enterprise_branch.capabilities import EnterpriseBranchOverlayAdapter
from nika.validation.symptom import custom

pytestmark = pytest.mark.unit


def _failure(monkeypatch, losses):
    it = iter(losses)
    monkeypatch.setattr(
        symptom_probes, "_rtp_quality", lambda *_: {"loss_percent": next(it)}
    )
    return SimpleNamespace(
        root_cause_name="vrf_dscp_remarking",
        net_env=SimpleNamespace(
            branch_overlay_capability=lambda: EnterpriseBranchOverlayAdapter(
                SimpleNamespace()
            )
        ),
    )


def test_baseline_remeasures_until_settled(monkeypatch):
    failure = _failure(monkeypatch, [10.3, 1.0])
    ok, sample = symptom_probes.vrf_dscp_baseline(failure, None)
    assert ok and failure.audit_state["rtp_baseline"] == 1.0
    assert sample["attempt_loss_percent"] == [10.3, 1.0]


def test_baseline_unreliable_when_never_settles(monkeypatch):
    failure = _failure(monkeypatch, [9.0, 8.0, 7.0])
    ok, sample = symptom_probes.vrf_dscp_baseline(failure, None)
    assert not ok and not sample["baseline_reliable"]


def test_delta_uses_lower_of_baseline_and_sham(monkeypatch):
    from nika.validation.symptom import evaluate_symptom

    instance = _failure(monkeypatch, [4.0, 0.5, 15.5])
    failure = instance.root_cause_name
    assert custom.evaluate_custom_baseline(failure, instance, None)[0]

    def measure():
        return evaluate_symptom(
            None, failure, None, scenario="enterprise_branch", instance=instance
        )

    assert measure()[0] is False  # sham
    instance.audit_state["rtp_baseline"] = 10.3  # noisy baseline
    ok, _ = measure()
    assert ok  # 15.5 - min(10.3, 0.5) >= 8
