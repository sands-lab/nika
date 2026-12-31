"""Read and publish benchmark and router configuration documents."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_yaml(text: str | bytes) -> Any:
    """Use LibYAML when installed, with SafeLoader as the pure Python fallback."""
    return yaml.load(text, Loader=_SAFE_LOADER)


def check_output_file(path: Path) -> None:
    """Check user-selected destinations before writing any of a set of files."""
    if (
        any(parent.is_symlink() for parent in path.absolute().parents)
        or path.is_symlink()
        or (path.exists() and not path.is_file())
    ):
        raise ValueError(f"Expected an unlinked output file: {path}")


def write_yaml_atomic(path: Path, payload: dict, *, dumper=yaml.SafeDumper) -> None:
    text = yaml.dump(payload, Dumper=dumper, sort_keys=False, allow_unicode=True)
    check_output_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, text)


def write_text_atomic(path: Path, text: str) -> None:
    """Publish complete text from a private directory on the same filesystem."""
    with TemporaryDirectory(dir=path.parent, prefix=".nika-write-") as temp:
        staged = Path(temp) / "document"
        staged.write_text(text, encoding="utf-8")
        check_output_file(path)
        if path.is_file():
            staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)
