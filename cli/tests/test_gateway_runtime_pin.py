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
    current = _build_script().source_digest()
    assert recorded == [current], (
        "The gateway facade's source differs from the pinned image's. On beast, "
        "run scripts/build_gateway_runtime_image.py from a clean checkout of this "
        "commit, then put its digest in runtime_proxy_image and "
        f"sha256:{current} on the line above it."
    )
