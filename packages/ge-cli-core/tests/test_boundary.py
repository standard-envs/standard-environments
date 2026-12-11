"""The shared modules load without Harbor, platform packages or third-party imports."""

from __future__ import annotations

import json
import subprocess
import sys

#: What a standalone `ge-cli-core` install lacks; `None` in `sys.modules` halts imports.
_REFUSED = ("ge_core", "harbor", "google", "ge_api", "pydantic")
#: Every module the package ships; a module added or lost fails here until listed.
_MODULES = (
    "ge_cli_core.bounded_tar",
    "ge_cli_core.credential_channel",
    "ge_cli_core.file_scrub",
    "ge_cli_core.gate",
    "ge_cli_core.gateway_protocol",
    "ge_cli_core.harbor",
    "ge_cli_core.harbor.agy_models",
    "ge_cli_core.harbor.errors",
    "ge_cli_core.harbor.pin",
    "ge_cli_core.harbor.reward_errors",
    "ge_cli_core.harbor.safe_read",
    "ge_cli_core.harbor.scaffold",
    "ge_cli_core.harbor.scoring",
    "ge_cli_core.harbor.task_instruction",
    "ge_cli_core.linear_shapes",
    "ge_cli_core.models",
    "ge_cli_core.models.credential",
    "ge_cli_core.models.job_env",
    "ge_cli_core.models.model_providers",
    "ge_cli_core.models.model_shapes",
    "ge_cli_core.models.platform_gateway_providers",
    "ge_cli_core.models.provider_upstreams",
    "ge_cli_core.scrub_cuts",
    "ge_cli_core.scrubber",
    "ge_cli_core.secret_scan",
    "ge_cli_core.task_layout",
    "ge_cli_core.task_path",
    "ge_cli_core.trace_layout",
)
#: The credential policies the package ships, with the keys its modules read from each.
_POLICIES = {
    "secret-filename-policy.json": ["secret_name_pattern", "template_suffixes"],
    "sensitive-key-policy.json": [
        "exact",
        "key_normalization",
        "safe_exact",
        "shapes",
        "suffixes",
    ],
}
_PROBE = """
import importlib, json, pkgutil, sys
from importlib.resources import files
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
policies = {{
    item.name: sorted(json.loads(item.read_text(encoding="utf-8")))
    for item in files("ge_cli_core").iterdir()
    if item.name.endswith(".json")
}}
loaded = {{name.split(".")[0] for name, module in sys.modules.items() if module}}
outside = loaded - before - set(sys.stdlib_module_names) - {{"ge_cli_core"}}
print(json.dumps({{
    "walked": walked,
    "outside": sorted(outside),
    "policies": policies,
    "refused": sorted(name for name in refused if sys.modules.get(name) is not None),
}}))
"""


def test_every_module_imports_with_only_the_standard_library() -> None:
    """A fresh interpreter, `ge_core` refused, imports each module on stdlib alone and
    reads both credential policies from `ge_cli_core`'s own files."""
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
    assert sorted(probe["policies"]) == sorted(_POLICIES)
    for name, keys in _POLICIES.items():
        assert set(keys) <= set(probe["policies"][name]), name
