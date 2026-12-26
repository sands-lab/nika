"""Release pins select the transport and describe the engine's supported options."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from nika import engine_protocol as protocol
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.fence import EngineFence, fenced_engine_proxy
from nika.benchmark_engine.server import create_engine_app
from nika.cli.commands.benchmark import benchmark_app
from nika.release.catalog import ReleaseError, load_release, verify_engine
from nika.release.freeze import freeze_release
from nika.run_config import default_run_config
from nika.run_config.loader import use_run_config
from nika.workflows.benchmark.run_settings import build_job_metadata, check_run_settings
from tests.benchmark.engine_helpers import TOKEN, StubEngine, serve
from tests.benchmark.trial_helpers import ROW_A, mini_cases_yaml, published_engine

pytestmark = pytest.mark.unit


def test_manifest_selects_version_before_describe(monkeypatch):
    monkeypatch.setattr(protocol, "SUPPORTED_API_VERSIONS", (1, 2))
    assert protocol.negotiate_api_version([2, 1]) == 2
    assert protocol.negotiate_api_version([1, 2], supported=[1]) == 1
    with pytest.raises(protocol.UnsupportedContractVersion):
        protocol.negotiate_api_version([3, 4])
    for constructor in (EngineClient, EngineFence):
        for invalid in (True, 3):
            with pytest.raises(protocol.UnsupportedContractVersion):
                constructor("http://unused", token=TOKEN, api_version=invalid)

    app = create_engine_app(StubEngine(), token=TOKEN)
    with TestClient(app) as http:
        assert http.post("/v3/describe", json={}).status_code == 404
        assert http.post("/v2/describe", json={}).status_code == 401

    release = load_release("0.2.0", read_tasks=False)
    with serve(app) as url, fenced_engine_proxy(url, token=TOKEN) as proxy:
        client = EngineClient(proxy.base_url, token=TOKEN, api_version=2)
        with patch.object(
            proxy.fence, "_forward", wraps=proxy.fence._forward
        ) as upstream:
            description = client.describe(release.version)
            assert upstream.call_args.args[0] == "v1/describe"
            assert client.api_version == proxy.fence.api_version == 1
            assert "capabilities" not in description.model_dump(mode="json")
        with pytest.raises(ReleaseError, match="pinned"):
            verify_engine(release, description.model_copy(update={"api_versions": [2]}))
        with fenced_engine_proxy(url, token=TOKEN, api_version=2) as second:
            v2 = EngineClient(second.base_url, token=TOKEN, api_version=2)
            assert v2.describe("future").release_version == "future"
            assert second.fence.forward("v1/describe", b"{}", TOKEN)[0] == 404


def _check_oracle_worker(client, handle, container):
    import io
    import threading
    from unittest.mock import Mock

    from nika.benchmark_engine import benchmark_engine, use_engine
    from nika.workflows.agent import run as agent_run
    from nika.workflows.benchmark import _oracle_worker, engine_lifecycle

    client.container = container
    record = Mock(session_id=handle.session_id, benchmark_version="0.2.0")
    record.resolve_agent_session_id.return_value = "opaque"
    with (
        use_engine(client),
        use_run_config(default_run_config()),
        patch.object(engine_lifecycle.subprocess, "Popen") as popen,
        patch.object(engine_lifecycle, "_send_frame") as send,
    ):
        process = popen.return_value.__enter__.return_value
        process.stdout = io.BytesIO(b"null\n")
        process.wait.return_value = 0
        agent_run.start_agent(
            "oracle", trial_handle=handle, trial_record=record, task_description="task"
        )
    payload = json.loads(send.call_args.args[1])
    assert payload["api_version"] == 1

    class HistoricalClient(EngineClient):
        def __init__(self, base_url, *, token):
            super().__init__(base_url, token=token, api_version=1)

    def diagnose(kind, **kwargs):
        assert kind == "oracle" and "api_version" not in kwargs
        benchmark_engine().schedule_operation(handle, "agent-ready")

    for constructor in (EngineClient, HistoricalClient):
        with (
            patch("nika.benchmark_engine.client.EngineClient", constructor),
            patch("nika.run_config.loader.set_run_config"),
            patch.object(agent_run, "start_agent", diagnose),
            patch("urllib.request.urlopen") as http,
        ):
            http.return_value.__enter__.return_value.read.return_value = (
                b'{"result": {}}'
            )
            assert _oracle_worker._run(payload.copy(), threading.Event()) is None
            assert (
                http.call_args.args[0].full_url
                == f"{client.base_url}/v1/schedule_operation"
            )


def test_lower_pin_survives_remote_fence_vm_and_offline_scoring(tmp_path, monkeypatch):
    from nika.benchmark_engine import use_engine
    from nika.benchmark_engine.container import EngineContainer
    from nika.firecracker import engine as vm
    from nika.release.provenance import build_provenance
    from nika.remote import engines
    from nika.remote.protocol import EngineStartRequest
    from nika.workflows.benchmark import engine_lifecycle, release_plan, trial_record

    monkeypatch.setattr(protocol, "SUPPORTED_API_VERSIONS", frozenset({1, 2}))
    for cls in (EngineClient, EngineFence):
        monkeypatch.setitem(cls.__init__.__kwdefaults__, "api_version", 2)
    for module in (engines, vm, trial_record, release_plan):
        monkeypatch.setattr(module, "API_VERSION", 2)

    release = load_release("0.2.0", split="dev")
    pin = release.manifest["engine"]
    client = EngineClient("http://unused", token=TOKEN)
    assert client.api_version == 2
    with (
        published_engine(release) as catalog,
        engine_lifecycle.release_engine(
            pin, results_root=tmp_path, name=release.version
        ) as identity,
    ):
        catalog.describe.return_value = catalog.describe.return_value.model_copy(
            update={"api_versions": [1, 2]}
        )
        with (
            use_engine(client),
            patch.object(client, "describe", catalog.describe),
            patch.object(client, "list_tasks", catalog.list_tasks),
        ):
            description, tasks = release_plan.verified_release_tasks(release)
            assert client.api_version == 1
            assert client.release_description == description
            client.select_release_api(release)
            assert client.release_description is None
            handle = protocol.TrialHandle(session_id="slot", trial_dir=str(tmp_path))
            assert (
                trial_record.engine_record(client, handle, release.version)[
                    "api_version"
                ]
                == 1
            )
        recorded = build_provenance(
            description, pinned=identity, commit=None, dirty=False
        )["engine"]
        assert recorded["api"] == 1

    image = recorded["image"]
    container = EngineContainer("engine", "id", image, image, client.base_url, TOKEN)
    _check_oracle_worker(client, handle, container)
    host = engines.EngineHost(staging_root=tmp_path / "lab")
    request = EngineStartRequest(
        release=release.version, engine=pin, results_root=str(tmp_path / "results")
    )
    with (
        patch.object(engines, "engine_image", return_value=image),
        patch.object(
            engines, "starting_engine_container", return_value=nullcontext(container)
        ),
        patch.object(engines, "wait_engine_ready"),
        patch("threading.Thread.start"),
    ):
        started = host.start(request)
        try:
            hosted = host.get(started.engine_id)
            assert (
                host.forward(started.engine_id, "v2/describe", b"{}", TOKEN)[0] == 404
            )
            assert hosted.fence.api_version == hosted.client().api_version == 1
        finally:
            host.stop(started.engine_id)

    with (
        patch(
            "nika.benchmark_engine.container.engine_container",
            return_value=nullcontext(container),
        ),
        patch.object(engine_lifecycle, "_recorded_image", return_value=image),
    ):
        with engine_lifecycle.release_engine_client(
            recorded,
            results_root=tmp_path,
            name="regrade",
            recorded=True,
            grading_only=True,
        ) as (scorer, _):
            assert scorer.api_version == 1

    trials, _ = release_plan.plan_release_trials(
        release,
        tasks,
        None,
        pinned_engine=identity,
        images=[],
        firecracker=True,
        check_images=False,
        lab_host_images=False,
    )
    variant = trials[0].engine_vm["engine"]
    assert variant["api_version"] == 1
    # Cleanup reconstructs the preflight snapshot key from a trial.
    assert vm.engine_variant(**variant)["engine"] == variant
    client.api_version = 2
    with (
        patch.object(vm, "_load_image"),
        patch.object(vm, "HostProxy"),
        patch.object(vm, "_start_docker_proxy"),
        patch.object(vm, "_stop_docker_proxy"),
        patch.object(vm, "wait_http_ok"),
        patch.object(vm, "VsockForwarder"),
        patch.object(vm, "guest_remote_token", return_value=TOKEN),
        patch.object(vm, "guest_exec"),
        patch("nika.remote.client.RemoteClient"),
        patch(
            "nika.benchmark_engine.lab_host.lab_host_engine",
            return_value=nullcontext((client, image)),
        ) as start,
        patch.object(client, "list_tasks") as listed,
    ):
        vm.prepare_engine(tmp_path / "uds", **variant)
        assert start.call_args.args[0]["api"] == {"version": 1}
        assert client.api_version == 1
        listed.assert_called_once_with(release.version, release.split)


def test_pin_recognition_requires_exact_commit():
    from nika.workflows.benchmark.run_settings import _normalize_pin_key

    assert _normalize_pin_key("custom:489acb5e74e4-custom") is None
    assert (
        _normalize_pin_key("489acb5e74e4607f5c1bde180dd3431485a17509") == "489acb5e74e4"
    )


@pytest.mark.parametrize("advertised", [True, None])
def test_runner_prefers_override_capabilities_to_legacy_tag(
    tmp_path, advertised, published_release
):
    from nika.workflows.benchmark.run import run_benchmark_from_release

    original = published_release("0.2.0", "test")
    pin = dict(original.manifest["engine"], image="nika:override")
    release = replace(original, manifest=dict(original.manifest, engine=pin))
    config = default_run_config()
    config.agent.tool_call_limits = {"diagnosis": 1}
    with (
        use_run_config(config),
        published_engine(release) as engine,
        patch("nika.workflows.benchmark.run.run_benchmark_trials") as run,
    ):
        if advertised:
            engine.describe.return_value = engine.describe.return_value.model_copy(
                update={"capabilities": {"tool_call_limits": True}}
            )
        with (
            nullcontext()
            if advertised
            else pytest.raises(ReleaseError, match="tool_call_limits")
        ):
            run_benchmark_from_release(
                release.version,
                "mock",
                None,
                None,
                None,
                release=release,
                result_dir=str(tmp_path),
                check_images=False,
                yes=True,
            )
        engine.describe.assert_called_once_with(release.version)
        assert run.call_count == int(bool(advertised))


@pytest.mark.parametrize("image", ["sha256:" + "a" * 64, "nika:5abbbbc3d90f"])
@pytest.mark.parametrize("advertised", [True, False])
def test_local_startup_uses_negotiated_capabilities(
    tmp_path, image, advertised, published_release
):
    from unittest.mock import Mock

    from nika.benchmark_engine.container import EngineContainer
    from nika.workflows.agent import run as agent_run
    from nika.workflows.benchmark import engine_lifecycle, release_plan

    release = published_release("0.2.0", "dev")
    config = default_run_config()
    config.agent.tool_call_limits = {"diagnosis": 1}
    record = Mock(
        session_id="slot", session_dir=str(tmp_path), benchmark_version=release.version
    )
    record.resolve_agent_session_id.return_value = "opaque"
    with (
        use_run_config(config),
        published_engine(release) as engine,
        engine_lifecycle.release_engine(
            release.manifest["engine"], results_root=tmp_path, name=release.version
        ),
        patch.object(engine_lifecycle, "run_oracle") as oracle,
        patch.object(agent_run, "create_agent"),
        patch.object(agent_run, "run_agent"),
    ):
        engine.container = EngineContainer(
            "engine", "id", image, image, "http://unused", TOKEN
        )
        engine.api_version = 1
        if advertised:
            engine.describe.return_value = engine.describe.return_value.model_copy(
                update={
                    "capabilities": {"native_oracle": True, "tool_call_limits": True}
                }
            )
        release_plan.verified_release_tasks(release)
        for kind in ("oracle", "mock"):
            with (
                nullcontext()
                if advertised
                else pytest.raises(ReleaseError, match="tool_call_limits")
            ):
                agent_run.start_agent(
                    kind, trial_record=record, task_description="task"
                )
        if advertised:
            assert oracle.call_args.kwargs["tool_call_limits"] == {"diagnosis": 1}
            assert engine.agent_endpoints.call_args.args[1].tool_call_limits == {
                "diagnosis": 1
            }
        else:
            oracle.assert_not_called()
            engine.agent_endpoints.assert_not_called()
        engine.describe.assert_called_once_with(release.version)


def test_advertised_capabilities_control_preflight(published_dev_manifest):
    original = published_dev_manifest
    description = BenchmarkEngine().describe(original.version)
    assert description.capabilities == {
        "tool_call_limits": True,
        "opaque_agent_id": True,
        "presence_checks": True,
        "native_oracle": True,
        "scheduled_trials": True,
    }
    future = replace(
        original,
        version="0.3.0",
        manifest={
            **original.manifest,
            "version": "0.3.0",
            "engine": {"tag": "future", "api": {"version": 1}},
        },
    )
    limited = description.model_copy(
        update={
            "engine_commit": None,
            "release_version": future.version,
            "capabilities": {"native_oracle": False, "tool_call_limits": False},
        }
    )
    config = default_run_config()
    config.agent.tool_call_limits = {"diagnosis": 0}
    with use_run_config(config):
        # A description overrides even a known legacy tag.
        check_run_settings(original, agent_type="oracle", description=description)
        with pytest.raises(ReleaseError, match="native_oracle"):
            check_run_settings(future, agent_type="oracle", description=limited)
        with pytest.raises(ReleaseError, match="tool_call_limits"):
            build_job_metadata(
                future,
                agent_type="byo.langgraph",
                model=None,
                case_timeout_sec=600,
                official=False,
                engine=limited,
            )


def test_freeze_hashes_published_bytes_and_validates_pin(tmp_path):
    source = mini_cases_yaml(tmp_path / "input.yaml", [ROW_A])
    dest = tmp_path / "release"
    with pytest.raises(ReleaseError, match="engine.tag"):
        freeze_release(version="0.3.0", source_cases=source, out_dir=dest, engine={})
    assert not dest.exists()
    release = freeze_release(
        version="0.3.0",
        source_cases=source,
        out_dir=dest,
        engine={"image": "nika:future"},
    )
    assert release.manifest["engine"] == {
        "image": "nika:future",
        "api": {"version": protocol.API_VERSION},
    }
    assert (
        release.manifest["splits"]["dev"]["sha256"]
        == hashlib.sha256((dest / "dev.yaml").read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("version", ["0.1.0", "0.2.0"])
def test_list_pairs_reordered_engine_tasks_by_id(version, published_release):
    release = published_release(version, "dev")
    with published_engine(release) as engine:
        tasks = engine.list_tasks.return_value.tasks
        tasks.reverse()
        result = CliRunner().invoke(
            benchmark_app, ["list", "--release", version, "--split", "dev", "--json"]
        )
        assert result.exit_code == 0, result.output
        assert [
            (entry["task_id"], entry["scenario"], entry["problem"])
            for entry in json.loads(result.stdout)
        ] == [(task.task_id, task.scenario, "+".join(task.faults)) for task in tasks]
