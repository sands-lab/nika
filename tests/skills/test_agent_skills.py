"""Repository skills stay loadable, within budget, and pointed at real files.

Coding agents load ``.agents/skills/*/SKILL.md`` by name and description, then
follow the relative links and repository paths in the body. A renamed file or
anchor silently sends the agent to nothing, so every link and every concrete
repository path in a skill must resolve.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
SKILL_FILES = sorted(SKILLS_DIR.glob("*/SKILL.md"))

MAX_LINES = 300
MAX_BYTES = 16 * 1024
MAX_DESCRIPTION_CHARS = 1024

_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_FENCE = re.compile(r"^(```|~~~).*?^\1", re.DOTALL | re.MULTILINE)
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_HTML_ANCHOR = re.compile(r"<a\s+(?:id|name)=\"([^\"]+)\"")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
# Top-level directories whose committed files a skill may cite by path.
_REPO_DIRS = (".agents/", "benchmark/", "docs/", "scripts/", "specs/", "src/", "tests/")
_PLACEHOLDER = re.compile(r"[<>*{}$ ]")


def _skill_id(path: Path) -> str:
    return path.parent.name


def _body_without_code_blocks(text: str) -> str:
    return _FENCE.sub("", text)


def _slug(heading: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = "".join(
        ch for ch in text.lower() if ch in " -_" or unicodedata.category(ch)[0] in "LMN"
    )
    return text.replace(" ", "-")


def _anchors(markdown: Path) -> set[str]:
    text = _body_without_code_blocks(markdown.read_text(encoding="utf-8"))
    anchors: set[str] = set(_HTML_ANCHOR.findall(text))
    seen: dict[str, int] = {}
    for heading in _HEADING.findall(text):
        slug = _slug(heading)
        count = seen.get(slug, 0)
        anchors.add(slug if count == 0 else f"{slug}-{count}")
        seen[slug] = count + 1
    return anchors


def test_skills_exist() -> None:
    assert SKILL_FILES, f"No skills found under {SKILLS_DIR}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=_skill_id)
def test_skill_frontmatter_names_and_describes_the_skill(skill: Path) -> None:
    match = _FRONTMATTER.match(skill.read_text(encoding="utf-8"))
    assert match, f"{skill}: start the file with YAML frontmatter between '---' lines"
    meta = yaml.safe_load(match.group(1))
    assert isinstance(meta, dict), f"{skill}: frontmatter must be a mapping"
    assert meta.get("name") == skill.parent.name, (
        f"{skill}: set 'name' to the directory name {skill.parent.name!r}"
    )
    description = meta.get("description")
    assert isinstance(description, str) and description.strip(), (
        f"{skill}: add a 'description' that says when to use the skill"
    )
    assert len(description) <= MAX_DESCRIPTION_CHARS, (
        f"{skill}: shorten 'description' to {MAX_DESCRIPTION_CHARS} characters"
    )


@pytest.mark.parametrize("skill", SKILL_FILES, ids=_skill_id)
def test_skill_stays_within_budget(skill: Path) -> None:
    data = skill.read_bytes()
    lines = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    assert lines < MAX_LINES, (
        f"{skill}: {lines} lines; move reference detail into a linked file "
        f"so SKILL.md stays under {MAX_LINES} lines"
    )
    assert len(data) <= MAX_BYTES, (
        f"{skill}: {len(data)} bytes; move reference detail into a linked file "
        f"so SKILL.md stays within {MAX_BYTES} bytes"
    )


@pytest.mark.parametrize("skill", SKILL_FILES, ids=_skill_id)
def test_skill_links_resolve(skill: Path) -> None:
    body = _body_without_code_blocks(skill.read_text(encoding="utf-8"))
    broken = []
    for target in _LINK.findall(body):
        if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue
        path_part, _, anchor = target.partition("#")
        resolved = (skill.parent / path_part).resolve()
        if not resolved.exists():
            broken.append(f"{target} (missing file)")
        elif anchor and resolved.suffix == ".md" and anchor not in _anchors(resolved):
            broken.append(f"{target} (missing anchor)")
    assert not broken, f"{skill}: fix these links:\n" + "\n".join(broken)


@pytest.mark.parametrize("skill", SKILL_FILES, ids=_skill_id)
def test_skill_repository_paths_exist(skill: Path) -> None:
    body = _body_without_code_blocks(skill.read_text(encoding="utf-8"))
    missing = sorted(
        {
            span
            for span in _CODE_SPAN.findall(body)
            if span.startswith(_REPO_DIRS)
            and not _PLACEHOLDER.search(span)
            and not (REPO_ROOT / span).exists()
        }
    )
    assert not missing, (
        f"{skill}: these repository paths do not exist; update or remove them:\n"
        + "\n".join(missing)
    )
