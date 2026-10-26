"""Keep the October 2026 Aikido security fixes in every shipped lockfile."""

import re
import subprocess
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
NODE_FLOOR = "24.22.1"
# Every `node:` tag is a Node image (codenames and ${VAR} too), except `node:node`.
NODE_IMAGE = re.compile(r"\bnode:(?!node\b)([^\s\"'@]+)")
ZERO = "@rocicorp/zero"


def _node_image_files() -> list[Path]:
    """Every tracked Dockerfile, task.toml and bundle.toml (where images are named)."""
    listed = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    names = {"task.toml", "bundle.toml"}
    return [
        ROOT / p
        for p in listed
        if "Dockerfile" in Path(p).name or Path(p).name in names
    ]


def test_nvmrc_is_at_the_node_floor() -> None:
    """The project's Node release, which every other pin follows, carries the fixes."""
    assert Version((ROOT / ".nvmrc").read_text().strip()) >= Version(NODE_FLOOR)


def test_every_node_pin_follows_nvmrc() -> None:
    """Fail when any Node image tag or `web/.npmrc` differs from `.nvmrc`'s release."""
    release = (ROOT / ".nvmrc").read_text().strip()
    npmrc = re.findall(
        r"^use-node-version=(\S+)$", (ROOT / "web/.npmrc").read_text(), re.M
    )
    stale = [f"web/.npmrc: {v}" for v in npmrc if v != release]
    for path in _node_image_files():
        for tag in NODE_IMAGE.findall(path.read_text()):
            if tag != release and not tag.startswith(f"{release}-"):
                stale.append(f"{path.relative_to(ROOT)}: node:{tag}")
    assert npmrc and not stale, stale


def test_the_zero_client_and_zero_cache_are_one_version() -> None:
    """Web's Zero client, zero-cache and its base image move together: zero-cache
    refuses a client whose sync protocol is newer than its own (2026-10-26, #1195)."""
    pins = {
        "web/package.json": _node_manifest_pins(ROOT / "web/package.json", ZERO),
        "services/zero/package.json": _node_manifest_pins(
            ROOT / "services/zero/package.json", ZERO
        ),
        "web/pnpm-lock.yaml": _node_locked_versions(ROOT / "web/pnpm-lock.yaml", ZERO),
        "services/zero/package-lock.json": _node_locked_versions(
            ROOT / "services/zero/package-lock.json", ZERO
        ),
        "services/zero/Dockerfile": re.findall(
            r"^FROM ghcr\.io/rocicorp/zero:([^@\s]+)@sha256:[0-9a-f]{64}\b",
            (ROOT / "services/zero/Dockerfile").read_text(),
            re.M,
        ),
    }
    assert all(pins.values()), pins
    assert len({v for versions in pins.values() for v in versions}) == 1, pins


def test_dependabot_moves_both_zero_pins_in_one_pull_request() -> None:
    """One npm update spans /web and /services/zero, grouped per dependency, so a Zero
    bump never reaches the client alone; the base image tag has its own watch."""
    import yaml

    updates = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())["updates"]
    (npm,) = [
        u
        for u in updates
        if u["package-ecosystem"] == "npm"
        and "/services/zero" in u.get("directories", [])
    ]
    (docker,) = [
        u
        for u in updates
        if u["package-ecosystem"] == "docker" and u.get("directory") == "/services/zero"
    ]
    assert "/web" in npm["directories"]
    assert npm["groups"]["zero"] == {"patterns": [ZERO], "group-by": "dependency-name"}
    assert npm["cooldown"]["default-days"] == docker["cooldown"]["default-days"] == 14


@pytest.mark.parametrize(
    "line,tag",
    [
        ("FROM node:iron-slim AS build", "iron-slim"),
        ("FROM node:bullseye", "bullseye"),
        ("FROM node:${NODE_VERSION}-slim", "${NODE_VERSION}-slim"),
        ("FROM node:24.22.1-trixie-slim@sha256:ab", "24.22.1-trixie-slim"),
        ("RUN chown node:node /app", None),
    ],
)
def test_the_node_image_matcher_sees_every_tag(line: str, tag: str | None) -> None:
    """Codenames and variable tags are Node images too; only `node:node` is not."""
    assert NODE_IMAGE.findall(line) == ([tag] if tag else [])
