"""The shared modules load without Harbor or platform packages, and with no third-party
import beyond the package's declared dependencies."""

from __future__ import annotations

import json
import subprocess
import sys

#: What a standalone install lacks, and `fcntl`, which Windows lacks; `None` in
#: `sys.modules` halts imports.
_REFUSED = ("ge_core", "harbor", "google", "ge_api", "fcntl")
#: The declared `pydantic`, `pathspec`, `packaging` and `regex`, and pydantic's own.
_DECLARED = (
    "annotated_types",
    "packaging",
    "pathspec",
    "pydantic",
    "pydantic_core",
    "regex",
    "typing_extensions",
    "typing_inspection",
)
#: Every module the package ships; a module added or lost fails here until listed.
_MODULES = (
    "ge_cli_core.antigravity_session",
    "ge_cli_core.bounded_tar",
    "ge_cli_core.claude_code_projection",
    "ge_cli_core.codex_exec_projection",
    "ge_cli_core.codex_projection",
    "ge_cli_core.codex_session",
    "ge_cli_core.credential_channel",
    "ge_cli_core.file_scrub",
    "ge_cli_core.gate",
    "ge_cli_core.gateway_protocol",
    "ge_cli_core.goose_projection",
    "ge_cli_core.grok_build_projection",
    "ge_cli_core.grok_session",
    "ge_cli_core.harbor",
    "ge_cli_core.harbor.agy_models",
    "ge_cli_core.harbor.errors",
    "ge_cli_core.harbor.pin",
    "ge_cli_core.harbor.publishable_files",
    "ge_cli_core.harbor.reward_errors",
    "ge_cli_core.harbor.safe_read",
    "ge_cli_core.harbor.scaffold",
    "ge_cli_core.harbor.scoring",
    "ge_cli_core.harbor.seat_scores",
    "ge_cli_core.harbor.supervisor",
    "ge_cli_core.harbor.task_identity",
    "ge_cli_core.harbor.task_instruction",
    "ge_cli_core.harness_package",
    "ge_cli_core.harness_shapes",
    "ge_cli_core.human_review",
    "ge_cli_core.job_history",
    "ge_cli_core.linear_shapes",
    "ge_cli_core.live_models",
    "ge_cli_core.models",
    "ge_cli_core.models.credential",
    "ge_cli_core.models.job_env",
    "ge_cli_core.models.model_providers",
    "ge_cli_core.models.model_shapes",
    "ge_cli_core.models.platform_gateway_providers",
    "ge_cli_core.models.provider_upstreams",
    "ge_cli_core.native_projection_registry",
    "ge_cli_core.pi_session",
    "ge_cli_core.repo_manifest",
    "ge_cli_core.sandbox_manifest",
    "ge_cli_core.scrub_cuts",
    "ge_cli_core.scrubber",
    "ge_cli_core.secret_scan",
    "ge_cli_core.task_layout",
    "ge_cli_core.task_path",
    "ge_cli_core.team",
    "ge_cli_core.trace_layout",
    "ge_cli_core.universal_projection",
    "ge_cli_core.workflow_names",
    "ge_cli_core.workflow_outcomes",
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
import importlib, json, pkgutil, sys, sysconfig
from importlib.resources import files
refused = {refused!r}
for name in refused:
    sys.modules[name] = None
sysconfig.get_config_vars()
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
outside -= set({declared!r})
print(json.dumps({{
    "walked": walked,
    "outside": sorted(outside),
    "policies": policies,
    "refused": sorted(name for name in refused if sys.modules.get(name) is not None),
}}))
"""


def test_every_module_imports_with_only_declared_dependencies() -> None:
    """A fresh interpreter, `ge_core` refused, imports each module with the stdlib and
    declared dependencies alone, and reads both credential policies from its files."""
    probe = _PROBE.format(refused=_REFUSED, declared=_DECLARED)
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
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
