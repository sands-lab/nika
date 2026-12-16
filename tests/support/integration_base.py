"""Shared bases for integration tests."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from nika.cli.main import app
from nika.execution.env_start import start_net_env
from nika.execution.fault_inject import inject_failure as inject_failure_workflow
from nika.execution.session_close import close_session
from nika.mcp.session_context import SESSION_ID_ENV, get_lab_name
from nika.net_env.isp.identity import is_isp_scenario
from nika.utils.session_id import (
    TEST_SESSION_TAG,
    resolve_session_tag,
    session_id_pattern,
)
from nika.utils.session_store import SessionStore

TEST_SESSION_ID_RE = session_id_pattern(TEST_SESSION_TAG)


def _parse_env_run_args(extra_args: list[str] | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    args = list(extra_args or [])
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-s", "--size") and i + 1 < len(args):
            kwargs["topo_size"] = args[i + 1]
            i += 2
        elif arg == "--topo" and i + 1 < len(args):
            kwargs["topo"] = args[i + 1]
            i += 2
        elif arg == "--igp" and i + 1 < len(args):
            kwargs["igp"] = args[i + 1]
            i += 2
        elif arg == "--metric-strategy" and i + 1 < len(args):
            kwargs["metric_strategy"] = args[i + 1]
            i += 2
        elif arg == "--constant-metric" and i + 1 < len(args):
            kwargs["constant_metric"] = int(args[i + 1])
            i += 2
        elif arg == "--bgp-mode" and i + 1 < len(args):
            kwargs["bgp_mode"] = args[i + 1]
            i += 2
        elif arg == "--rpki":
            kwargs["rpki"] = True
            i += 1
        elif arg == "--no-rpki":
            kwargs["rpki"] = False
            i += 1
        elif arg == "--backend" and i + 1 < len(args):
            kwargs["backend"] = args[i + 1]
            i += 2
        elif arg == "--device-profile" and i + 1 < len(args):
            kwargs["device_profile"] = args[i + 1]
            i += 2
        elif arg == "--no-redeploy":
            kwargs["redeploy"] = False
            i += 1
        elif arg == "--telemetry" and i + 1 < len(args):
            kwargs.setdefault("telemetry", []).append(args[i + 1])
            i += 2
        elif arg == "--instance-tag" and i + 1 < len(args):
            kwargs["instance_tag"] = args[i + 1]
            i += 2
        elif arg == "--result_dir" and i + 1 < len(args):
            kwargs["result_dir"] = args[i + 1]
            i += 2
        else:
            raise ValueError(f"Unsupported env run arg: {arg!r}")
    return kwargs


def _parse_inject_args(extra_args: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    i = 0
    while i < len(extra_args):
        if extra_args[i] == "--set" and i + 1 < len(extra_args):
            key, _, value = extra_args[i + 1].partition("=")
            overrides[key] = value
            i += 2
        else:
            i += 1
    return overrides


class IntegrationMixin:
    """Workflow API helpers and shared session assertions."""

    @staticmethod
    def _start_env(scenario: str, extra_args: list[str] | None = None) -> str:
        kwargs = _parse_env_run_args(extra_args)
        topo_size = kwargs.pop("topo_size", None)
        return start_net_env(
            scenario,
            topo_size,
            session_tag=resolve_session_tag(context="test"),
            **kwargs,
        )

    @staticmethod
    def _close_session(session_id: str) -> None:
        close_session(session_id=session_id)

    def _inject_failure(
        self,
        failure: str,
        params: dict[str, str] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        sid = session_id or getattr(self, "session_id", None)
        if sid is None:
            raise ValueError("session_id is required")
        inject_params = dict(
            params
            if params is not None
            else self._benchmark_inject_from_yaml(
                self.SCENARIO,
                failure,
                self._topo_size_from_env_args(),
            )
        )
        inject_failure_workflow(
            [failure], session_id=sid, param_overrides=inject_params
        )

    def _inject_multi_failure(
        self,
        failures: list[str],
        params: dict[str, dict[str, str]],
        *,
        session_id: str | None = None,
    ) -> None:
        sid = session_id or getattr(self, "session_id", None)
        if sid is None:
            raise ValueError("session_id is required")
        inject_failure_workflow(failures, session_id=sid, param_overrides=params)

    def _run_agent(
        self,
        *,
        agent_type: str,
        model: str | None = None,
        llm_provider: str | None = None,
        max_steps: int | None = None,
        reasoning_effort: str | None = None,
        session_id: str | None = None,
    ) -> None:
        from nika.workflows.agent.run import start_agent

        start_agent(
            agent_type,
            llm_provider,
            model,
            max_steps,
            session_id=session_id or getattr(self, "session_id", None),
            reasoning_effort=reasoning_effort,
            stream_output=False,
        )

    def _session_row(self, session_id: str | None = None) -> dict:
        sid = session_id or getattr(self, "session_id", None)
        if sid is None:
            raise ValueError("session_id is required")
        return SessionStore().get_session(sid)

    def _assert_session_ready(self, session_id: str, scenario: str) -> dict:
        row = self._session_row(session_id)
        assert row["session_id"] == session_id
        assert row["status"] == "running"
        assert row["scenario_name"] == scenario
        assert row.get("lab_name") is not None, "lab_name must be set after env run"
        assert scenario in row["lab_name"]
        assert re.search(
            TEST_SESSION_ID_RE,
            session_id,
        ), f"session_id must match YYYYMMDD-HHMMSS-{TEST_SESSION_TAG}-{{6hex}}"
        if os.environ.get(SESSION_ID_ENV) == session_id:
            assert get_lab_name() == row["lab_name"]
        return row

    def _scenario_kwargs(self, session_id: str | None = None) -> dict:
        row = self._session_row(session_id)
        kwargs = dict(row.get("scenario_params") or {})
        if row.get("lab_name"):
            kwargs["lab_name"] = row["lab_name"]
        if is_isp_scenario(str(row.get("scenario_name") or "")):
            kwargs.pop("topo_size", None)
        elif row.get("scenario_topo_size") is not None:
            kwargs["topo_size"] = row["scenario_topo_size"]
        return kwargs

    def _failure(self, cls_, session_id: str | None = None):
        scenario = (
            getattr(self, "SCENARIO", None)
            or self._session_row(session_id)["scenario_name"]
        )
        return cls_(scenario_name=scenario, **self._scenario_kwargs(session_id))

    def _topo_size_from_env_args(self) -> str:
        args = getattr(self, "ENV_RUN_ARGS", [])
        if "-s" in args:
            return args[args.index("-s") + 1]
        return ""

    @staticmethod
    def _benchmark_inject_from_yaml(
        scenario: str,
        failure: str,
        topo_size: str = "",
    ) -> dict[str, str]:
        from tests.benchmark.helpers import (
            inject_params_from_benchmark_yaml,
        )

        return inject_params_from_benchmark_yaml(scenario, failure, topo_size)

    def _assert_failure_injected(
        self, failure: str | list[str], session_id: str | None = None
    ) -> None:
        row = self._session_row(session_id)
        names = [failure] if isinstance(failure, str) else failure
        latest = {
            record["problem_name"]: record["status"]
            for record in row["failure_injections"]
        }
        for name in names:
            assert latest.get(name) == "injected", (name, latest)
        gt_path = Path(row["session_dir"]) / "ground_truth.json"
        gt = json.loads(gt_path.read_text(encoding="utf-8"))
        assert gt.get("is_anomaly") is True
        if isinstance(failure, list):
            assert gt.get("failure_domain") == "multiple_faults"
        causes = gt["root_causes"]
        assert len(causes) >= len(names)
        assert set(names) <= {item["fault_type"] for item in causes}
        for item in causes:
            resource_id = item.get("resource_id") or (item.get("resource") or {}).get(
                "id", ""
            )
            assert resource_id.startswith(("node/", "interface/", "link/", "k8s/")), (
                resource_id
            )


IntegrationTestCase = IntegrationMixin


class CliIntegrationMixin(IntegrationMixin):
    """Typer CLI runner for tests that exercise command-line behavior."""

    runner: CliRunner

    @pytest.fixture(scope="class")
    @classmethod
    def cli_runner(cls) -> CliRunner:
        return CliRunner()

    @pytest.fixture(autouse=True)
    def _bind_cli_runner(self, cli_runner: CliRunner) -> None:
        type(self).runner = cli_runner

    def _invoke_ok(self, args: list[str]) -> str:
        result = self.runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        return result.output


CliIntegrationTestCase = CliIntegrationMixin


class PerTestEnvMixin(IntegrationMixin):
    """Start a fresh lab per test; bind operations to NIKA_SESSION_ID."""

    SCENARIO: ClassVar[str]
    ENV_RUN_ARGS: ClassVar[list[str]] = []

    session_id: str
    _prev_nika_session_id: str | None

    @pytest.fixture(autouse=True)
    def _per_test_env(self):
        self.session_id = self._start_env(self.SCENARIO, self.ENV_RUN_ARGS)
        self._prev_nika_session_id = os.environ.get(SESSION_ID_ENV)
        os.environ[SESSION_ID_ENV] = self.session_id
        try:
            self._assert_session_ready(self.session_id, self.SCENARIO)
            yield
        finally:
            # Close even when setup asserts fail (pytest skips post-yield teardown).
            if getattr(self, "session_id", None):
                self._close_session(self.session_id)
            if getattr(self, "_prev_nika_session_id", None) is None:
                os.environ.pop(SESSION_ID_ENV, None)
            else:
                os.environ[SESSION_ID_ENV] = self._prev_nika_session_id

    def _scenario_kwargs(self, session_id: str | None = None) -> dict:
        return super()._scenario_kwargs(session_id or self.session_id)

    def _failure(self, cls_):
        return super()._failure(cls_, self.session_id)

    @property
    def lab_name(self) -> str:
        return self._session_row(self.session_id)["lab_name"]


class SharedSessionMixin(IntegrationMixin):
    """Start one lab for the whole test class; optionally inject a failure up front."""

    SCENARIO: ClassVar[str]
    ENV_RUN_ARGS: ClassVar[list[str]] = []
    INJECT_FAILURE: ClassVar[str | None] = None
    INJECT_ARGS: ClassVar[list[str]] = []
    INJECT_PARAMS: ClassVar[dict[str, str] | None] = None

    session_id: str

    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def _shared_session(cls):
        cls.session_id = cls._start_env(cls.SCENARIO, cls.ENV_RUN_ARGS)
        try:
            if cls.INJECT_FAILURE is not None:
                params = (
                    dict(cls.INJECT_PARAMS)
                    if cls.INJECT_PARAMS
                    else _parse_inject_args(cls.INJECT_ARGS)
                )
                inject_failure_workflow(
                    [cls.INJECT_FAILURE],
                    session_id=cls.session_id,
                    param_overrides=params or None,
                )
            yield
        finally:
            # Close on inject failure, test errors, and KeyboardInterrupt.
            if getattr(cls, "session_id", None):
                cls._close_session(cls.session_id)


SharedSessionTestCase = SharedSessionMixin


class PipelineMixin(IntegrationMixin):
    """One test owns its session through diagnosis, closure and evaluation."""

    session_id: str | None = None
    session_dir: Path | None = None
    _closed = False

    def _close_pipeline(self) -> None:
        if self.session_id and not self._closed:
            self._close_session(self.session_id)
            self._closed = True

    @pytest.fixture(autouse=True)
    def _pipeline_cleanup(self):
        try:
            yield
        finally:
            self._close_pipeline()

    def _load_json(self, filename: str) -> dict:
        assert self.session_dir is not None
        return json.loads((self.session_dir / filename).read_text(encoding="utf-8"))

    def _load_jsonl(self, filename: str) -> list[dict]:
        assert self.session_dir is not None
        return [
            json.loads(line)
            for line in (self.session_dir / filename)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
