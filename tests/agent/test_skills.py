from __future__ import annotations

import shutil

import pytest

from agent.cli.opencode.opencode_worker import SKILLS_DEST as OPENCODE_SKILLS_DEST
from agent.utils.skills import (
    DEFAULT_SKILLS_ROOT,
    TEST_SKILL_NAME,
    claude_skills_package_dir,
    diagnosis_prompt_with_skills,
    prepare_claude_workspace,
    prepare_codex_workspace,
    prepare_skill_workspace,
    resolve_skills_root,
    resolve_test_skill_dir,
    skills_enabled,
)
from agent.utils.template import (
    OVERALL_DIAGNOSIS_PROMPT,
    SKILLS_PROMPT_SUFFIX,
    TEST_SKILLS_PROMPT_SUFFIX,
)
from tests.agent._assertions import marker_before_first_mcp_tool, skill_invoked

pytestmark = pytest.mark.unit


def test_default_skill_package_excludes_test_data(agent_task):
    agent_task(enable_skills=True)
    assert skills_enabled()
    root = resolve_skills_root()
    assert not (root / "test_skills").exists()
    assert not (root / "skills" / TEST_SKILL_NAME).exists()
    test_dir = resolve_test_skill_dir()
    assert test_dir and "tests" in test_dir.parts
    assert (test_dir / "SKILL.md").is_file()
    package = claude_skills_package_dir()
    assert package and (package / ".claude/CLAUDE.md").is_file()
    assert not (package / ".claude/skills" / TEST_SKILL_NAME / "SKILL.md").exists()


def test_disabled_skills_leave_prompt_and_workspace_untouched(agent_task, tmp_path):
    agent_task(enable_skills=False)
    assert not skills_enabled()
    assert claude_skills_package_dir() is None
    assert (
        diagnosis_prompt_with_skills(OVERALL_DIAGNOSIS_PROMPT)
        == OVERALL_DIAGNOSIS_PROMPT
    )
    prepare_skill_workspace(tmp_path, OPENCODE_SKILLS_DEST)
    assert not (tmp_path / OPENCODE_SKILLS_DEST).exists()


def test_diagnosis_prompt_requires_a_complete_skill(agent_task):
    workspace = agent_task(enable_skills=True)
    package = workspace / "skills"
    package.mkdir()
    assert resolve_skills_root() == package.resolve()
    skill = package / "skills/routing/SKILL.md"
    skill.parent.mkdir(parents=True)
    assert (
        diagnosis_prompt_with_skills(OVERALL_DIAGNOSIS_PROMPT)
        == OVERALL_DIAGNOSIS_PROMPT
    )
    skill.write_text("Routing diagnostics")
    prompt = diagnosis_prompt_with_skills(OVERALL_DIAGNOSIS_PROMPT)
    assert SKILLS_PROMPT_SUFFIX in prompt and TEST_SKILL_NAME not in prompt
    test_prompt = diagnosis_prompt_with_skills(
        OVERALL_DIAGNOSIS_PROMPT, include_test_skill=True
    )
    assert TEST_SKILLS_PROMPT_SUFFIX in test_prompt
    agent_task(enable_skills=False)
    assert (
        diagnosis_prompt_with_skills(OVERALL_DIAGNOSIS_PROMPT)
        == OVERALL_DIAGNOSIS_PROMPT
    )


@pytest.mark.parametrize("include", [False, True], ids=["default", "with-test-skill"])
def test_workspace_skill_layout(agent_task, tmp_path, include):
    agent_task(enable_skills=True)
    # Omit the flag in the default case to check accidental opt-in.
    options = {"include_test_skill": True} if include else {}
    claude, opencode, codex = (
        tmp_path / "claude",
        tmp_path / "opencode",
        tmp_path / "codex",
    )
    for workspace in (claude, opencode, codex):
        workspace.mkdir()
    prepare_claude_workspace(claude, **options)
    assert (claude / ".claude").exists()
    prepare_skill_workspace(opencode, OPENCODE_SKILLS_DEST, **options)
    assert (opencode / OPENCODE_SKILLS_DEST).is_dir()
    assert not (opencode / "AGENTS.md").exists()
    prepare_codex_workspace(codex, **options)
    assert (TEST_SKILL_NAME in (codex / "AGENTS.md").read_text()) is include
    for dest in (
        claude / ".claude/skills",
        opencode / OPENCODE_SKILLS_DEST,
        codex / ".agents/skills",
    ):
        skill = dest / TEST_SKILL_NAME
        if include:
            assert (skill / "SKILL.md").is_file()
        else:
            assert not skill.exists()


def test_packaged_test_skill_is_visible_without_changing_the_instructions(
    agent_task, tmp_path
):
    package = agent_task(enable_skills=True) / "skills"
    src = resolve_test_skill_dir()
    assert src is not None
    shutil.copytree(src, package / "skills" / TEST_SKILL_NAME)
    prompt = diagnosis_prompt_with_skills(OVERALL_DIAGNOSIS_PROMPT)
    assert SKILLS_PROMPT_SUFFIX in prompt
    assert TEST_SKILLS_PROMPT_SUFFIX not in prompt
    codex = tmp_path / "codex"
    codex.mkdir()
    prepare_codex_workspace(codex)
    assert (codex / ".agents/skills" / TEST_SKILL_NAME / "SKILL.md").is_file()
    assert TEST_SKILL_NAME not in (codex / "AGENTS.md").read_text()
    shutil.copytree(DEFAULT_SKILLS_ROOT, package, dirs_exist_ok=True)
    dest = package / ".claude/skills" / TEST_SKILL_NAME
    if not dest.exists():
        shutil.copytree(src, dest)
    claude = tmp_path / "claude"
    claude.mkdir()
    prepare_claude_workspace(claude)
    assert (claude / ".claude/skills" / TEST_SKILL_NAME / "SKILL.md").is_file()


def test_skill_tool_inputs():
    claude = {
        "event": "tool_start",
        "tool": {"name": "Skill"},
        "input": "{'skill': 'skill-loading-check'}",
    }
    opencode = {
        "event": "tool_start",
        "tool": {"name": "skill"},
        "input": '{"name": "skill-loading-check"}',
    }
    call = {
        "type": "tool_use",
        "name": "Skill",
        "input": {"skill": "skill-loading-check"},
    }
    raw = {"type": "assistant", "message": {"content": [call]}}
    assert skill_invoked([claude])
    assert skill_invoked([opencode])
    assert skill_invoked([{"event": "assistant", "claude_event": raw}])


def test_skill_marker_must_precede_network_tools():
    marker = {"event": "llm_end", "text": "SKILL_LOADING_CHECK_ACTIVE"}
    network = {
        "event": "tool_start",
        "tool": {"name": "get_reachability"},
        "input": "{}",
    }
    skill = {
        "event": "tool_start",
        "tool": {"name": "skill"},
        "input": '{"name": "skill-loading-check"}',
    }
    assert marker_before_first_mcp_tool([marker, network])
    assert marker_before_first_mcp_tool([skill, marker, network])
    assert not marker_before_first_mcp_tool([network, marker])
