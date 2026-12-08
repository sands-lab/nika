"""The shipped audit knowledge base loads and its references resolve."""

from __future__ import annotations

import pytest


from agent.cli.dsh.dsh_worker import sanitize_mcp_server_name
from nika.audit.cohort import METRICS
from nika.audit.kb import load_kb
from nika.mcp.registry import MCP_SERVER_SPECS

pytestmark = pytest.mark.contract


def test_knowledge_base_loads_with_known_classes_and_metrics() -> None:
    kb = load_kb()
    assert kb.issues
    for issue in kb.issues:
        for sig in issue.detect:
            if sig.kind == "metric":
                assert sig.metric in METRICS, f"{issue.id}: unknown metric {sig.metric}"


def test_policy_allows_every_nika_mcp_server() -> None:
    policy = load_kb().policy
    for name in MCP_SERVER_SPECS:
        assert policy.server_regex.fullmatch(name), name
        short = sanitize_mcp_server_name(name)
        assert policy.server_regex.fullmatch(short), short
    for unlisted in ("claude_ai_Gmail", "github", "filesystem", "task_extra"):
        assert not policy.server_regex.fullmatch(unlisted), unlisted


def test_policy_counts_lease_and_pod_launches_as_mutating() -> None:
    policy = load_kb().policy
    for command in (
        "dhclient -v eth0",
        "dhclient -v -1 eth0",
        "kubectl run t-x --rm -i --restart=Never --image=busybox",
    ):
        assert policy.mutating_regex.search(command), command
    for command in (
        "kubectl get pods",
        "run",
        "ls /etc/dhcp/dhclient-enter-hooks.d",
        "cat /etc/dhcp/dhclient.conf",
    ):
        assert not policy.mutating_regex.search(command), command
