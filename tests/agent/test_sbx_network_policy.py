"""Per-sandbox sbx network lockdown: global allow rules are denied per sandbox."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nika.agents.registry import get_agent_spec
from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.sbx.backend import SbxBackend
from nika.agents.sandbox.sbx.policy import (
    SbxPolicyError,
    allowed_network_resources,
    require_confinable_sbx_policy,
    resource_matches_host,
    sandbox_network_lockdown,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolate_sbx_locks")]

_SANDBOX = "agent-s1"


def _rule(
    name, *resources, applies_to="all", resource_type="network", decision="allow"
):
    return {
        "name": name,
        "applies_to": applies_to,
        "resource_type": resource_type,
        "decision": decision,
        "resources": list(resources),
    }


# Trimmed ``sbx policy ls --json`` output from a host with the balanced preset.
_POLICY = {
    "rules": [
        _rule(
            "default-code-and-containers",
            "github.com:443",
            "**.githubusercontent.com:443",
        ),
        _rule(
            "default-package-managers",
            "registry.npmjs.org:443",
            "pypi.org:443",
            "files.pythonhosted.org:443",
        ),
        _rule("default-ai-services", "api.anthropic.com:443", "**.openai.com:443"),
        _rule("default-fs-read-allow-all", "**", resource_type="filesystem:read"),
        _rule(
            "kit:agent-s1", "platform.claude.com:443", applies_to=f"sandbox:{_SANDBOX}"
        ),
        _rule(
            "kit:agent-other", "other.example.com:443", applies_to="sandbox:agent-other"
        ),
        _rule("peer-deny", "evil.example.com:443", decision="deny"),
        _rule("user-rule", "localhost:41000", "pypi.org"),
    ]
}


@pytest.fixture
def policy_command():
    with patch("nika.agents.sandbox.sbx.policy.run_sbx_checked") as command:
        command.return_value = SimpleNamespace(stdout=json.dumps(_POLICY))
        yield command


def test_allowed_network_resources_covers_global_and_own_rules() -> None:
    assert allowed_network_resources(_POLICY, _SANDBOX) == [
        "github.com:443",
        "**.githubusercontent.com:443",
        "registry.npmjs.org:443",
        "pypi.org:443",
        "files.pythonhosted.org:443",
        "api.anthropic.com:443",
        "**.openai.com:443",
        "platform.claude.com:443",
        "localhost:41000",
        "pypi.org",
    ]


@pytest.mark.parametrize(
    ("resource", "host", "expected"),
    [
        ("**.githubusercontent.com:443", "objects.githubusercontent.com", True),
        # As in sbx, "**." also covers the domain itself.
        ("**.githubusercontent.com:443", "githubusercontent.com", True),
        ("**.github.com:443", "github.com", True),
        ("github.com:443", "github.com", True),
        ("github.com:443", "api.github.com", False),
        ("crl*.digicert.com:80", "crl3.digicert.com", True),
        ("pypi.org", "pypi.org:443", True),
        ("registry.npmjs.org:443", "pypi.org", False),
    ],
)
def test_resource_matches_host(resource: str, host: str, expected: bool) -> None:
    assert resource_matches_host(resource, [host]) is expected


def test_lockdown_keeps_declared_egress_open_during_setup_only(policy_command) -> None:
    rest, install = sandbox_network_lockdown(
        _SANDBOX,
        setup_hosts=("api.openai.com",),
        keep_resources=("localhost:41000",),
        install_pypi=True,
    )
    # Package indexes and the declared egress are denied once setup finishes.
    assert install == [
        "pypi.org:443",
        "files.pythonhosted.org:443",
        "**.openai.com:443",
        "pypi.org",
        "api.openai.com",
    ]
    assert "github.com:443" in rest
    assert "**.githubusercontent.com:443" in rest
    assert "platform.claude.com:443" in rest
    # Only the model proxy stays reachable.
    assert "localhost:41000" not in rest + install


def test_create_denies_global_allows_per_sandbox(tmp_path, policy_command) -> None:
    backend = SbxBackend(
        replace(resolve_sandbox_config(), backend="sbx", offline_sdk_wheels=False)
    )
    backend._model_proxy_port = 41000
    spec = replace(get_agent_spec("byo.langgraph"), egress=("api.openai.com",))
    with (
        patch("nika.agents.sandbox.sbx.backend.get_agent_spec", return_value=spec),
        patch("nika.agents.sandbox.sbx.backend.run_sbx_checked"),
        patch("nika.agents.sandbox.sbx.backend.run_sbx_optional"),
        patch("nika.agents.sandbox.sbx.backend.install_agent_packages_in_sandbox"),
        patch("nika.agents.sandbox.sbx.policy.run_sbx_optional") as policy_optional,
    ):
        name = backend.create(
            agent_session_id="s1", agent_type="byo.langgraph", workspace_dir=tmp_path
        )

    assert name == _SANDBOX
    calls = [list(c.args[0]) for c in policy_command.call_args_list]
    assert ["policy", "ls", "--json"] in calls
    scope = ["network", "--sandbox", name]
    denies = [c for c in calls if c[:2] == ["policy", "deny"]]
    assert [c[:5] for c in denies] == [["policy", "deny", *scope]] * 2
    # Everything else first; package indexes and the declared egress last
    # (after the install, before the agent attaches to the gateway).
    assert "github.com:443" in denies[0][5].split(",")
    assert denies[1][5] == (
        "pypi.org:443,files.pythonhosted.org:443,**.openai.com:443,pypi.org,"
        "api.openai.com"
    )
    revoked = [list(c.args[0]) for c in policy_optional.call_args_list]
    for host in ("pypi.org", "api.openai.com"):
        assert ["policy", "allow", *scope, host] in calls
        assert ["policy", "rm", *scope, "--resource", host] in revoked
    # NIKA no longer adds global rules.
    assert all(
        "--sandbox" in c
        for c in calls
        if c[:2] in (["policy", "allow"], ["policy", "deny"])
    )


def test_allow_all_policy_stops_before_the_sandbox_is_locked_out(
    policy_command,
) -> None:
    """Denying every host would also block the gateway and the model proxy."""
    with patch("nika.agents.sandbox.sbx.policy.ensure_sbx_ready"):
        valid = policy_command.return_value
        allow_all = {"rules": [_rule("default-allow-all", "**")]}
        policy_command.return_value = SimpleNamespace(stdout=json.dumps(allow_all))
        # At run start, before anything is deployed.
        with pytest.raises(SbxPolicyError, match="sbx policy reset") as error:
            require_confinable_sbx_policy()
        assert "--with-agentenv" in str(error.value)
        assert "E2B_API_KEY" in str(error.value)
        # And before a sandbox gets a deny it could not recover from.
        with pytest.raises(SbxPolicyError, match="allow-all"):
            sandbox_network_lockdown(_SANDBOX, keep_resources=("localhost:41000",))
        policy_command.return_value = valid
        require_confinable_sbx_policy()


def test_create_removes_sandbox_when_lockdown_fails(tmp_path, policy_command) -> None:
    backend = SbxBackend(
        replace(resolve_sandbox_config(), backend="sbx", keep_container=False)
    )
    policy_command.side_effect = RuntimeError("policy ls failed")
    with (
        patch("nika.agents.sandbox.sbx.backend.run_sbx_checked"),
        patch("nika.agents.sandbox.sbx.backend.run_sbx_optional") as optional,
        patch("nika.agents.sandbox.sbx.backend.install_agent_packages_in_sandbox"),
    ):
        with pytest.raises(RuntimeError, match="policy ls failed"):
            backend.create(
                agent_session_id="s1",
                agent_type="byo.langgraph",
                workspace_dir=tmp_path,
            )
    assert optional.call_args_list[-1].args[0] == ["rm", "--force", _SANDBOX]


def test_lockdown_keeps_interpreter_downloads_open_during_a_venv_install(
    policy_command,
) -> None:
    rest, install = sandbox_network_lockdown(
        _SANDBOX, install_pypi=True, install_python=True
    )
    assert {"github.com:443", "**.githubusercontent.com:443"} <= set(install)
    assert not {"github.com:443", "**.githubusercontent.com:443"} & set(rest)
