"""Load one plugin script by its path, never by its file stem.
A second file of the same name stays a different module in this process.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

_NON_IDENTIFIER = re.compile(r"[^0-9A-Za-z]+")


def load(path: Path) -> ModuleType:
    """Return the module for this file, cached under a path-derived name."""
    resolved = path.resolve()
    name = _module_name(resolved)
    cached = sys.modules.get(name)
    if isinstance(cached, ModuleType):
        found = getattr(cached, "__file__", None)
        if found is None or Path(found).resolve() != resolved:
            raise ImportError(name)
        return cached
    spec = importlib.util.spec_from_file_location(name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(str(resolved))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _module_name(path: Path) -> str:
    """Slug the plugins-relative path plus a digest of the resolved path."""
    parts = path.parts
    relative = parts
    if "packages" in parts:
        index = parts.index("packages")
        if index + 1 < len(parts) and parts[index + 1] == "plugins":
            relative = parts[index + 2 :]
    slug = _NON_IDENTIFIER.sub("_", "_".join(relative)).strip("_")
    digest = hashlib.sha256(path.as_posix().encode()).hexdigest()[:12]
    return f"ge_plugin_script_{slug}_{digest}"
