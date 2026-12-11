"""Every `ge_cli_core` module imports with no `ge_core` and nothing beyond the standard
library, so `se` can depend on this package alone (ADR-0030)."""

from __future__ import annotations

import json
import subprocess
import sys

#: What a standalone `ge-cli-core` install lacks; `None` in `sys.modules` halts imports.
_REFUSED = ("ge_core", "harbor", "google", "ge_api")
#: Every module the package ships; a module added or lost fails here until listed.
_MODULES = (
    "ge_cli_core.credential_channel",
    "ge_cli_core.gate",
    "ge_cli_core.harbor",
    "ge_cli_core.harbor.errors",
    "ge_cli_core.harbor.pin",
    "ge_cli_core.harbor.reward_errors",
    "ge_cli_core.harbor.safe_read",
    "ge_cli_core.harbor.scaffold",
    "ge_cli_core.harbor.scoring",
    "ge_cli_core.harbor.task_instruction",
    "ge_cli_core.task_layout",
    "ge_cli_core.task_path",
    "ge_cli_core.trace_layout",
)
_PROBE = """
import importlib, json, pkgutil, sys
refused = {refused!r}
for name in refused:
    sys.modules[name] = None
before = {{name.split(".")[0] for name in sys.modules}}
def fail(name):
    raise ImportError(name)
import ge_cli_core
walked = sorted(
    module.name
    for module in pkgutil.walk_packages(ge_cli_core.__path__, "ge_cli_core.", fail)
)
for name in walked:
    importlib.import_module(name)
loaded = {{name.split(".")[0] for name, module in sys.modules.items() if module}}
outside = loaded - before - set(sys.stdlib_module_names) - {{"ge_cli_core"}}
print(json.dumps({{
    "walked": walked,
    "outside": sorted(outside),
    "refused": sorted(name for name in refused if sys.modules.get(name) is not None),
}}))
"""


def test_every_module_imports_with_only_the_standard_library() -> None:
    """A fresh interpreter, `ge_core` refused, imports each module on stdlib alone."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE.format(refused=_REFUSED)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    probe = json.loads(result.stdout.splitlines()[-1])
    assert probe["walked"] == list(_MODULES)
    assert probe["outside"] == []
    assert probe["refused"] == []
