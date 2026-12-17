import pytest

from nika.config import state_dir
from nika.rollout import RolloutRequest, RolloutResult

pytestmark = pytest.mark.unit


def test_episode_contract_accepts_native_and_firecracker():
    for backend in ("native", "firecracker"):
        request = RolloutRequest.model_validate(
            {
                "request_id": "policy/task-42/attempt-2",
                "task": {"scenario": "dc_clos", "failure": "healthy", "topo_size": "s"},
                "run_config": {
                    "agent": {"type": "external"},
                    "nika": {"execution": {"mode": backend}},
                },
            }
        )
        assert RolloutRequest.model_validate_json(request.model_dump_json()) == request
    result = RolloutResult(
        request_id="attempt",
        request_sha256="a",
        outcome="infra_failed",
        reward=None,
        returncode=1,
        artifacts={},
    )
    assert result.reward is None


def test_worktree_state_override_requires_absolute_path(monkeypatch, tmp_path):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path))
    assert state_dir() == tmp_path
    monkeypatch.setenv("NIKA_STATE_DIR", "relative")
    with pytest.raises(ValueError, match="absolute"):
        state_dir()


@pytest.mark.parametrize(
    ("outcome", "status", "metrics", "reward"),
    [
        ("success", None, {"rca_f1": 0.25}, 0.25),
        ("success", "grading_error", {"rca_f1": 0.25}, None),
        ("success", None, {"score_status": "scored", "rca_f1": 0.0}, 0.0),
        ("agent_failed", "no_submission", {}, 0.0),
        ("agent_failed", "infra_error", {}, None),
        ("agent_failed", None, {"score_status": "grading_error"}, None),
        ("agent_failed", None, {}, 0.0),
        ("infra_failed", None, {}, None),
    ],
)
def test_rollout_preserves_native_outcomes_and_refuses_output_reuse(
    tmp_path, monkeypatch, outcome, status, metrics, reward
):
    import json
    from types import SimpleNamespace

    from nika.rollout import api

    output = tmp_path / "attempt"
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        trial = output / "native/trials/trial"
        trial.mkdir(parents=True)
        (trial / "run.json").write_text(
            json.dumps(
                {"outcome": outcome, "session_id": "owned", "score_status": status}
            )
        )
        if metrics:
            (trial / "eval_metrics.json").write_text(json.dumps(metrics))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(api.subprocess, "run", execute)
    request = RolloutRequest(
        request_id="policy/task/attempt",
        task={"scenario": "dc_clos", "failure": "healthy"},
        run_config={},
    )
    result = api.run_rollout(request, output)
    assert result.outcome == outcome and result.reward == reward
    assert result.score_status == metrics.get("score_status", status)
    assert result.session_id == "owned"
    assert (output / result.artifacts["run.json"]).is_file()
    with pytest.raises(FileExistsError):
        api.run_rollout(request, output)
    assert len(commands) == 1


def test_rollout_request_validates_task_and_process_group(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pydantic import ValidationError

    from nika.rollout import api

    with pytest.raises(ValidationError):
        RolloutRequest.model_validate(
            {
                "request_id": "bad/task",
                "task": {"scenario": "nonexistent_scenario", "failure": "healthy"},
                "run_config": {},
            }
        )
    with pytest.raises(ValidationError):
        RolloutResult(
            request_id="bad/outcome",
            request_sha256="a",
            outcome="bogus",  # type: ignore[arg-type]
            reward=None,
            returncode=1,
            artifacts={},
        )

    captured: list[dict] = []

    def execute(command, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(api.subprocess, "run", execute)
    request = RolloutRequest.model_validate(
        {
            "request_id": "pg/test",
            "task": {"scenario": "dc_clos", "failure": "healthy", "topo_size": "s"},
            "run_config": {},
        }
    )
    api.run_rollout(request, tmp_path / "run")
    assert len(captured) == 1
    assert captured[0].get("start_new_session") is not True
    assert "cwd" not in captured[0]

    captured.clear()
    with_project = RolloutRequest.model_validate(
        {
            "request_id": "pg/test-project",
            "task": {"scenario": "dc_clos", "failure": "healthy", "topo_size": "s"},
            "run_config": {},
            "agent_project": tmp_path,
        }
    )
    api.run_rollout(with_project, tmp_path / "run-project")
    assert len(captured) == 2
    assert all(call.get("start_new_session") is not True for call in captured)
    assert all("cwd" not in call for call in captured)
