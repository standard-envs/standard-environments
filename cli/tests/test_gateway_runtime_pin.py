"""The pinned gateway facade image is built from the facade source in this tree."""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VARIABLES = ROOT / "infra/litellm/gcp/variables.tf"
RECORDED = re.compile(r"^# Built from facade source sha256:([0-9a-f]{64})", re.M)


def _build_script():
    """Load `scripts/build_gateway_runtime_image.py`, which is not a package module."""
    path = ROOT / "scripts/build_gateway_runtime_image.py"
    spec = importlib.util.spec_from_file_location("build_gateway_runtime_image", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_pinned_facade_image_matches_the_facade_source() -> None:
    """Fail when the facade changed since `runtime_proxy_image`'s image was built."""
    recorded = RECORDED.findall(VARIABLES.read_text())
    # Review 2026-11-10: the digest runs `uv export`, so a uv release that changed its
    # output would ask for a re-record; that text is the image's requirements.txt, and
    # the Mac and beast both run uv 0.13.5.
    current = _build_script().source_digest()
    assert recorded == [current], (
        "The gateway facade's source differs from the pinned image's. On beast, "
        "run scripts/build_gateway_runtime_image.py from a clean checkout of this "
        "commit, then record the image digest and facade source sha256 it prints."
    )


def test_every_workspace_package_the_facade_installs_counts_as_its_source() -> None:
    """A workspace package added to the facade's export joins the digest unasked."""
    export = (
        "-e ./packages/ge-cloud-run-identity\n"
        "-e ./packages/ge-telemetry\n"
        "-e ./services/gateway-runtime\n"
        "annotated-doc==0.0.5\n"
        "annotated-types==0.8.0\n"
    )
    assert _build_script().workspace_sources(export) == [
        "packages/ge-cloud-run-identity/src",
        "packages/ge-cloud-run-identity/pyproject.toml",
        "packages/ge-telemetry/src",
        "packages/ge-telemetry/pyproject.toml",
        "services/gateway-runtime/src",
        "services/gateway-runtime/pyproject.toml",
    ]
