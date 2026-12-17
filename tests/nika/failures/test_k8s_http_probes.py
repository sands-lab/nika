"""Service-entry probes reuse the scenario's declared HTTP request."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.failures.management_orchestration_plane import k8s_probes as mgmt_probes
from nika.failures.service_networking import k8s_probes as svc_probes
from nika.failures.support.kubernetes import probes
from nika.net_env.k8s_lab.lab import K8sFatTreeBGP
from nika.net_env.llmd_lab.lab import (
    INFERENCE_CHAT_BODY,
    INFERENCE_CHAT_URL,
    LLMDInferenceCluster,
)

pytestmark = pytest.mark.unit


def test_weather_backend_request_reaches_the_database():
    env = K8sFatTreeBGP()
    failure = SimpleNamespace(net_env=env)
    req = probes.backend_request(failure, "http://datacenter.com/weather")
    assert req.url == "http://datacenter.com/weather?location=London"
    assert probes.backend_request(failure, "http://datacenter.com/word").url.endswith(
        "/word"
    )
    assert probes.backend_request(failure, req.url).url == req.url


def test_llmd_backend_request_is_chat_completions() -> None:
    env = LLMDInferenceCluster()
    req = probes.backend_request(SimpleNamespace(net_env=env), "http://200.0.0.240/")
    assert req.method == "POST"
    assert req.url == INFERENCE_CHAT_URL
    assert req.body == INFERENCE_CHAT_BODY
    assert req.succeeded("200", '{"choices":[{"message":{"content":"ok"}}]}')
    assert not req.succeeded("404", "Not Found")
    assert not req.succeeded("200", "{}")
    assert not req.succeeded("000", "")


def test_backend_request_defaults_to_get() -> None:
    req = probes.backend_request(
        SimpleNamespace(net_env=SimpleNamespace()),
        "http://datacenter.com/word",
    )
    assert req.method == "GET"
    assert req.url == "http://datacenter.com/word"
    assert req.body is None
    assert req.succeeded("200", "")
    assert req.succeeded("404", "")
    assert not req.succeeded("500", "")
    assert not req.succeeded("000", "")


@pytest.mark.parametrize(
    "probe,sample,expected",
    [
        (probes.target_port_broken, {}, True),
        (svc_probes.selector_broken, {"endpoints": [], "pods_ready": True}, True),
        (svc_probes.selector_broken, {"endpoints": [], "pods_ready": False}, False),
        (
            mgmt_probes.replicas_zero_broken,
            {"replicas": 0, "pods": 0, "ready_pods": 0},
            True,
        ),
        (
            mgmt_probes.replicas_zero_broken,
            {"replicas": 0, "pods": 1, "ready_pods": 0},
            False,
        ),
    ],
)
def test_service_failure_needs_isolated_outage_and_cluster_evidence(
    monkeypatch, probe, sample, expected
):
    # A 200 with no inference result is still a failed request.
    codes = {"app": "200", "sibling": "200"}
    failure = SimpleNamespace(
        service_ref="app",
        deployment_ref="deploy",
        root_cause_name=probe.__name__,
        audit_state={
            "service_codes": dict.fromkeys(codes, "200"),
            "service_probes": {
                "app": probes.HttpProbeRequest(url="app", success_contains="choices"),
                "sibling": probes.HttpProbeRequest(url="sibling"),
            },
        },
    )
    monkeypatch.setattr(probes, "k8s_client", lambda _: "client")
    monkeypatch.setattr(
        probes, "http_exchange", lambda _, client, req: (codes[req.url], "")
    )
    monkeypatch.setattr(mgmt_probes, "_deployment_sample", lambda _: sample)
    monkeypatch.setattr(svc_probes, "_selector_sample", lambda _: sample)
    monkeypatch.setattr(probes, "wait_for", lambda check: check())
    ok, result = probe(failure, None)
    assert ok is result["verified"] is expected
    assert result["details"]["codes"] == codes
    if expected:
        codes["sibling"] = "503"
        assert not probe(failure, None)[0]
