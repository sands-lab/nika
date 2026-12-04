"""Stage the matched K=5 checkpoints and the sixth submission locally."""

import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path("audit-archive")
OUT = Path(__file__).resolve().parent / "pilot"
TRAJECTORIES = Path("nika-trajectories/trajectories/0.2.0")
INPUTS = ROOT / "refexp/final/inputs"
ARMS = {
    "gpt": ROOT / "model2/gpt61",
    "qthink": ROOT / "model2/qwen-rerun/think",
}


def digest(root):
    if root.is_file():
        return hashlib.sha256(root.read_bytes()).hexdigest()
    payload = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def main():
    inventory = json.loads((INPUTS / "qwen_replay.json").read_text())
    submissions = [item["submission"] for item in inventory[:6]]
    assert len(submissions) == len(set(submissions)) == 6
    submission = submissions[-1]
    assert len(list((TRAJECTORIES / submission / "trials").iterdir())) == 255
    for arm, source in ARMS.items():
        stage = OUT / arm
        stage.mkdir(parents=True, exist_ok=False)
        manifest = {}
        for name in ("src", "prepared", "replay"):
            source_path = source / name
            stage_path = stage / name
            shutil.copytree(source_path, stage_path, ignore=shutil.ignore_patterns("__pycache__"))
            source_digest = digest(source_path)
            assert source_digest == digest(stage_path), (arm, name)
            manifest[name] = source_digest
        for name, selected in (("prepare_inventory", [submission]), ("inventory", submissions)):
            path = stage / name
            path.mkdir()
            for sub in selected:
                (path / sub).symlink_to(TRAJECTORIES / sub, target_is_directory=True)
        assert len(json.loads((stage / "replay/replay.json").read_text())) == 5
        manifest["K05_KB"] = digest(stage / "replay/kb")
        audit_skill = stage / "src/.agents/skills/nika-submission-audit"
        manifest["seed_KB"] = digest(audit_skill / "kb")
        manifest["detectors"] = digest(audit_skill / "scripts/auditlib/detectors.py")
        manifest["scanner"] = digest(audit_skill / "scripts/auditlib/scan.py")
        manifest["frozen_mappings"] = digest(INPUTS / f"{arm}_mapping.json")
        if arm == "gpt":
            wrapper = stage / "bin/codex_usage.py"
            wrapper.parent.mkdir()
            shutil.copy2(source / "bin/codex_usage.py", wrapper)
            manifest["codex_wrapper"] = digest(wrapper)
            entry = stage / "src/experiment/submission_audit/scan_eval.py"
            old_wrapper = str(source / "bin/codex_usage.py")
            content = entry.read_text()
            assert content.count(old_wrapper) == 1
            entry.write_text(content.replace(old_wrapper, str(wrapper)))
            manifest["source_after_wrapper_relocation"] = digest(stage / "src")
        (stage / "checkpoint.json").write_text(
            json.dumps({"submission": submission, "sha256": manifest}, indent=2) + "\n"
        )


if __name__ == "__main__":
    main()
