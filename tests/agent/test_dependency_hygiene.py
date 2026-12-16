"""Keep sandbox installs and agent-only entry points independent of host extras."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def test_sandbox_requirements_are_exact():
    files = sorted((ROOT / "src/nika/agents/sandbox/requirements").rglob("*.txt"))
    assert files
    for path in files:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            line = line.partition("#")[0].strip()
            if not line:
                continue
            pins = list(Requirement(line).specifier)
            assert (
                len(pins) == 1
                and pins[0].operator == "=="
                and "*" not in pins[0].version
            ), f"{path.name}:{number}: {line}"


@pytest.mark.parametrize(
    "imports",
    [
        "import nika.cli.main, nika.cli.commands.benchmark, nika.cli.commands.session, nika.execution.session_close",
        "from agent import CONTRACT_VERSION, DiagnosisAgent; import agent.runtime",
    ],
    ids=["cli", "sdk"],
)
def test_agent_only_cold_imports(imports):
    code = """import sys
for module in ("docker", "Kathara", "kubernetes"):
    sys.modules[module] = None
"""
    subprocess.run(
        [sys.executable, "-c", code + imports],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]
            ),
        },
        check=True,
    )


def _workflow_yaml(path: Path):
    text = path.read_text()
    anchors = [
        tok
        for tok in yaml.scan(text)
        if isinstance(tok, (yaml.AnchorToken, yaml.AliasToken))
    ]
    assert not anchors, f"{path} uses unsupported YAML anchors/aliases"
    return yaml.safe_load(text)


@pytest.mark.parametrize("workflow", ["ci", "nightly", "release-engine-verify"])
def test_current_checkout_sync_is_frozen(workflow):
    # Both release verification jobs install today's frontend. The historical
    # engine is built separately from its own archived Dockerfile.
    setup = "./.github/actions/setup-locked-uv"
    lock_steps = _workflow_yaml(ROOT / setup / "action.yml")["runs"]["steps"]
    jobs = _workflow_yaml(ROOT / ".github/workflows" / f"{workflow}.yml")["jobs"]
    syncs = 0
    for job in jobs.values():
        commands = "\n".join(
            command.get("run", "")
            for step in job.get("steps", [])
            for command in (lock_steps if step.get("uses") == setup else [step])
        )
        for match in re.finditer(r"\buv sync\b(.*)", commands):
            syncs += 1
            assert "--frozen" in match[1].split()
            assert "uv lock --check" in commands[: match.start()]
    assert syncs


@pytest.mark.parametrize("override", [False, True])
def test_compile_requirements_shared_cache(tmp_path, override):
    main = tmp_path / "main"
    checkout = tmp_path / "linked"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "compile_agent_requirements.sh"
    script.write_bytes((ROOT / "scripts" / script.name).read_bytes())
    package = checkout / "src/nika"
    package.mkdir(parents=True)
    for module in ("__init__.py", "config.py"):
        (package / module).write_bytes((ROOT / "src/nika" / module).read_bytes())
    # A linked worktree's Git metadata points back to the common directory.
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    linked = main / ".git/worktrees/linked"
    linked.mkdir(parents=True)
    (linked / "commondir").write_text("../..\n")
    (linked / "HEAD").write_text("ref: refs/heads/linked\n")
    (checkout / ".git").write_text(f"gitdir: {linked}\n")

    # Fail the export after recording the temporary directory.
    uv = scripts / "uv"
    uv.write_text(
        '#!/bin/sh\nfind "$PWD" -type d -path "*/compile-agent-reqs/*" >&2\nexit 1\n'
    )
    uv.chmod(0o755)
    state = tmp_path / "state"
    result = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{scripts}:{os.environ['PATH']}",
            "NIKA_STATE_DIR": str(state) if override else "",
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1
    cache = (state if override else main) / ".nika_cache"
    work = Path(result.stderr.strip())
    assert work.parent == cache / "compile-agent-reqs"
    assert not work.exists()
