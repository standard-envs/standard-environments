from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        root = Path(self.root)
        canonical = root.parents[1] / "okf/agents/catalog.json"
        packaged = root / "src/ge_core/data/agent_catalog.json"
        source = canonical if canonical.is_file() else packaged
        destination = (
            "src/ge_core/data/agent_catalog.json"
            if self.target_name == "sdist"
            else "ge_core/data/agent_catalog.json"
        )
        build_data["force_include"][str(source)] = destination
