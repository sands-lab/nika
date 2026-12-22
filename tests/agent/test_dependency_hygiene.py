"""Keep sandbox installs and agent-only entry points independent of host extras."""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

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


def _exact_pins(specs: list[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in specs:
        req = Requirement(raw)
        specifiers = list(req.specifier)
        if (
            len(specifiers) == 1
            and specifiers[0].operator == "=="
            and "*" not in specifiers[0].version
        ):
            name = canonicalize_name(req.name)
            version = specifiers[0].version
            if name in pins:
                assert pins[name] == version, (
                    f"Conflicting exact pins for {name}: {pins[name]} vs {version}"
                )
            pins[name] = version
    return pins


def _read_txt_pins(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.partition("#")[0].strip()
        if not line:
            continue
        req = Requirement(line)
        (spec,) = list(req.specifier)
        pins[canonicalize_name(req.name)] = spec.version
    return pins


def test_sandbox_requirements_match_manifest_pins():
    root_toml = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    root_specs: list[str] = list(root_toml["project"]["dependencies"])
    for group in root_toml["project"].get("optional-dependencies", {}).values():
        root_specs.extend(group)
    for group in root_toml.get("dependency-groups", {}).values():
        root_specs.extend(entry for entry in group if isinstance(entry, str))
    root_pins = _exact_pins(root_specs)

    sdk_toml = tomllib.loads(
        (ROOT / "sdk/python/pyproject.toml").read_text(encoding="utf-8")
    )
    sdk_submission = sdk_toml["project"]["optional-dependencies"]["submission"]
    sdk_pins = _exact_pins(sdk_submission)
    assert len(sdk_pins) == len(sdk_submission), (
        "All sdk/python submission dependencies must use exact == pins"
    )
    for name, version in sdk_pins.items():
        assert root_pins.get(name) == version, (
            f"sdk/python submission pins {name}=={version}, "
            f"but root pyproject.toml has {root_pins.get(name)!r}"
        )

    req_dir = ROOT / "src/nika/agents/sandbox/requirements"
    txt_files = sorted(req_dir.glob("*.txt"))
    assert txt_files
    for txt_path in txt_files:
        txt_pins = _read_txt_pins(txt_path)
        in_path = txt_path.with_suffix(".in")
        assert in_path.is_file(), f"Missing {in_path.name} for {txt_path.name}"
        top_level = [
            canonicalize_name(Requirement(line.partition("#")[0].strip()).name)
            for line in in_path.read_text(encoding="utf-8").splitlines()
            if line.partition("#")[0].strip()
        ]
        for name in top_level:
            assert name in txt_pins, f"{txt_path.name} missing top-level {name}"
            if name in root_pins:
                assert txt_pins[name] == root_pins[name], (
                    f"{txt_path.name} pins {name}=={txt_pins[name]}, "
                    f"expected {root_pins[name]} from pyproject.toml"
                )
        for name, version in txt_pins.items():
            if name in root_pins:
                assert version == root_pins[name], (
                    f"{txt_path.name} pins {name}=={version}, "
                    f"expected {root_pins[name]} from pyproject.toml"
                )

    langgraph_pins = _read_txt_pins(req_dir / "langgraph.txt")
    for name, version in sdk_pins.items():
        assert langgraph_pins.get(name) == version, (
            f"langgraph.txt pins {name}=={langgraph_pins.get(name)!r}, "
            f"expected {version} from sdk/python/pyproject.toml"
        )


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
    for module in ("__init__.py", "config.py", "utils/errors.py"):
        dest = package / module
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((ROOT / "src/nika" / module).read_bytes())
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
