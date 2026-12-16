"""Build the SDK from the same harness sources that the host stages."""

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class HarnessSources(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        if (root / "agent").is_dir():
            return  # A source distribution already contains the selected modules.
        src = root.parents[1] / "src"
        for package in (
            "agent",
            "agent/runtime",
            "agent/utils",
            "agent/llm",
            "agent/byo",
            "agent/byo/langgraph",
            "agent/byo/langgraph/phases",
        ):
            for path in (src / package).iterdir():
                if path.suffix == ".py" and path.is_file():
                    build_data["force_include"][str(path)] = path.relative_to(
                        src
                    ).as_posix()
