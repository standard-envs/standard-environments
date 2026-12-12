"""Exclude inherited VCS ignore files from the published source distribution."""

import os
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    """Strip .gitignore entries Hatchling locates outside the package root."""

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        """Drop force-included .gitignore files when building an sdist."""
        if self.target_name != "sdist":
            return
        force_include = build_data.get("force_include", {})
        for src, dest in list(force_include.items()):
            if (
                os.path.basename(dest) == ".gitignore"
                or os.path.basename(src) == ".gitignore"
            ):
                force_include.pop(src, None)
