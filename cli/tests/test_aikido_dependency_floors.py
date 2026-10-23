"""Keep the October 2026 Aikido security fixes in every shipped lockfile."""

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
        ("uv.lock", "certifi", "2026.10.19"),
        ("infra/litellm/uv.lock", "certifi", "2026.10.19"),
        ("uv.lock", "pillow", "13.0.0"),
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


def _node_locked_versions(lock: Path, package: str) -> list[str]:
    """Return every version of a package in a pnpm or npm lockfile."""
    import json

    import yaml

    if lock.suffix == ".json":
        entries = json.loads(lock.read_text())["packages"]
        return [
            entry["version"]
            for key, entry in entries.items()
            if key.rsplit("node_modules/", 1)[-1] == package
        ]
    entries = yaml.safe_load(lock.read_text())["packages"]
    return [
        key.rsplit("@", 1)[1] for key in entries if key.rsplit("@", 1)[0] == package
    ]


def _node_manifest_pins(manifest: Path, package: str) -> list[str]:
    """Return the versions a package.json pins for a package, overrides included."""
    import json

    document = json.loads(manifest.read_text())
    sections = [document.get(name, {}) for name in ("dependencies", "devDependencies")]
    sections += [
        document.get("overrides", {}),
        document.get("pnpm", {}).get("overrides", {}),
    ]
    return [section[package] for section in sections if package in section]


# Rows are the packages the advisories name; eslint-config-next is absent on purpose:
# it is a dev-only lint config that tracks next's version but no advisory covers it.
@pytest.mark.parametrize(
    "lock,package,floor,pinned",
    [
        ("web/pnpm-lock.yaml", "next", "16.4.1", True),
        ("ramp-up/pnpm-lock.yaml", "next", "16.4.1", True),
        ("web/pnpm-lock.yaml", "sharp", "0.35.5", False),
        ("ramp-up/pnpm-lock.yaml", "sharp", "0.35.5", False),
        ("landing/pnpm-lock.yaml", "sharp", "0.35.5", True),
        ("web/pnpm-lock.yaml", "tinypool", "2.1.2", True),
        ("services/zero/package-lock.json", "tinypool", "2.1.2", True),
        ("ramp-up/pnpm-lock.yaml", "seroval", "1.6.3", False),
        ("ramp-up/pnpm-lock.yaml", "dompurify", "3.4.17", True),
    ],
)
def test_node_security_floor(lock: str, package: str, floor: str, pinned: bool) -> None:
    """Require the manifest pin and every locked copy to include the advisory fixes."""
    manifest = (ROOT / lock).parent / "package.json"
    pins = _node_manifest_pins(manifest, package)
    assert pins or not pinned, f"{package} pin or override missing from {manifest}"
    assert all(Version(pin) >= Version(floor) for pin in pins), pins
    versions = _node_locked_versions(ROOT / lock, package)
    assert versions, f"{package} missing from {lock}"
    assert all(Version(version) >= Version(floor) for version in versions), versions


@pytest.mark.parametrize("package", ["pypdf", "pillow"])
def test_verifier_image_uses_the_document_parser_pin(package: str) -> None:
    """The shipped verifier must use ge-criteria's fixed version of each parser."""
    manifest = tomllib.loads((ROOT / "packages/ge-criteria/pyproject.toml").read_text())
    project = manifest["project"]
    declared = project["dependencies"] + project["optional-dependencies"]["documents"]
    pins = [pin for pin in declared if pin.startswith(f"{package}==")]
    image = (ROOT / "images/verifier/Dockerfile").read_text()
    installed = re.findall(rf'^\s*"({package}==[^"\n]+)"\s*\\$', image, re.MULTILINE)
    assert len(pins) == 1
    assert installed == pins


# Node's 2026-10-20 security releases (TLS hostname bypass, Brotli RCE, eMudhra roots).
@pytest.mark.parametrize(
    "path,pattern,floor",
    [
        (".nvmrc", r"^(\d+\.\d+\.\d+)$", "24.22.1"),
        ("web/.npmrc", r"^use-node-version=(\d+\.\d+\.\d+)$", "24.22.1"),
        ("images/verifier/Dockerfile", r"^FROM node:(\d+\.\d+\.\d+)-", "24.22.1"),
        (
            "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.Dockerfile",
            r"^FROM node:(\d+\.\d+\.\d+)-",
            "22.23.4",
        ),
    ],
)
def test_node_runtime_floor(path: str, pattern: str, floor: str) -> None:
    """Require every pinned Node runtime to be at or past its patched release line."""
    versions = re.findall(pattern, (ROOT / path).read_text(), re.MULTILINE)
    assert versions, f"no Node version in {path}"
    assert all(Version(version) >= Version(floor) for version in versions), versions
