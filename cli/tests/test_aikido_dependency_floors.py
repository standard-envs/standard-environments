"""Keep the October 2026 Aikido security fixes in both shipped Python locks."""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "lock,package,floor",
    [
        ("uv.lock", "urllib3", "2.8.0"),
        ("infra/litellm/uv.lock", "urllib3", "2.8.0"),
        ("uv.lock", "huggingface-hub", "1.32.0"),
        ("infra/litellm/uv.lock", "huggingface-hub", "1.32.0"),
        ("uv.lock", "pypdf", "6.19.0"),
        ("infra/litellm/uv.lock", "starlette", "1.3.1"),
        ("infra/litellm/uv.lock", "oauthlib", "4.0.0"),
    ],
)
def test_aikido_security_floor(lock: str, package: str, floor: str) -> None:
    """Require every locked copy to include all unmasked advisory fixes."""
    document = tomllib.loads((ROOT / lock).read_text())
    versions = [
        item["version"] for item in document["package"] if item["name"] == package
    ]
    assert versions, f"{package} missing from {lock}"
    assert all(Version(version) >= Version(floor) for version in versions), versions


def test_nextjs_security_floor() -> None:
    """Require the Next.js runtime and lock to include all nine reported fixes."""
    import json

    import yaml

    manifest = json.loads((ROOT / "web/package.json").read_text())
    assert Version(manifest["dependencies"]["next"]) >= Version("16.3.8")
    lock = yaml.safe_load((ROOT / "web/pnpm-lock.yaml").read_text())
    versions = [
        key.removeprefix("next@") for key in lock["packages"] if key.startswith("next@")
    ]
    assert versions
    assert all(Version(version) >= Version("16.3.8") for version in versions)


def test_verifier_image_uses_the_document_parser_pin() -> None:
    """The shipped verifier must use the document extra's fixed pypdf version."""
    manifest = tomllib.loads((ROOT / "packages/ge-criteria/pyproject.toml").read_text())
    pins = [
        pin
        for pin in manifest["project"]["optional-dependencies"]["documents"]
        if pin.startswith("pypdf==")
    ]
    image = (ROOT / "images/verifier/Dockerfile").read_text()
    installed = re.findall(r'^\s*"(pypdf==[^"\n]+)"\s*\\$', image, re.MULTILINE)
    assert len(pins) == 1
    assert installed == pins
