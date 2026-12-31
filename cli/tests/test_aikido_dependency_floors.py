"""Keep Aikido security fixes in every shipped lockfile."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path
from typing import NamedTuple

import pytest
from packaging.version import Version

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The tracked files each check reads (`scripts/repo_scans.py` has the grammar).
SCANS = {
    "images": ("**/*Dockerfile*", "**/task.toml", "**/bundle.toml"),
    "uv_pins": ("**/*Dockerfile*", "**/*.sh", ".github/workflows/**"),
    "npm_locks": ("**/*package-lock.json",),
}


@pytest.mark.parametrize(
    "lock,package,floor",
    [
        ("uv.lock", "urllib3", "2.8.0"),
        ("infra/litellm/uv.lock", "urllib3", "2.8.0"),
        ("uv.lock", "huggingface-hub", "1.32.0"),
        ("infra/litellm/uv.lock", "huggingface-hub", "1.32.0"),
        ("uv.lock", "pypdf", "7.2.0"),
        ("infra/litellm/uv.lock", "starlette", "1.3.1"),
        # GHSA-f56c-v883-vx8r: quadratic parameter parsing, fixed in 0.163.2.
        ("infra/litellm/uv.lock", "fastapi", "0.163.2"),
        ("infra/litellm/uv.lock", "oauthlib", "4.0.1"),
        # GHSA-3r8g-cqwr-jr29, GHSA-qpmf-fgh3-ff25: fixed in 2.14.2; 2.14.4 drops jiter
        # 0.18.0's memory issues. pydantic pins pydantic-core exactly: one row, both.
        ("uv.lock", "pydantic", "2.14.4"),
        ("infra/litellm/uv.lock", "pydantic", "2.14.4"),
        ("uv.lock", "certifi", "2026.10.19"),
        ("infra/litellm/uv.lock", "certifi", "2026.10.19"),
        ("uv.lock", "pillow", "13.0.0"),
        # GHSA-2xm2-c8xx-p9vh: bundled roots trust compromised eMudhra intermediates.
        ("uv.lock", "grpcio", "1.83.2"),
        # Dependabot 2026-12-22: okf/research/dependabot-2026-12-22.md.
        ("uv.lock", "aiohttp", "3.14.4"),
        ("infra/litellm/uv.lock", "aiohttp", "3.14.4"),
        ("uv.lock", "dnspython", "2.9.2"),
        ("infra/litellm/uv.lock", "dnspython", "2.9.2"),
        ("uv.lock", "filelock", "4.3.0"),
        ("infra/litellm/uv.lock", "filelock", "4.3.0"),
        ("uv.lock", "multidict", "6.9.1"),
        ("infra/litellm/uv.lock", "multidict", "6.9.1"),
        ("uv.lock", "pyjwt", "2.15.0"),
        ("infra/litellm/uv.lock", "pyjwt", "2.15.0"),
        ("uv.lock", "mako", "1.4.2"),
        ("uv.lock", "opentelemetry-api", "1.45.2"),
        ("uv.lock", "pyasn1", "0.6.5"),
        ("uv.lock", "semver", "3.1.3"),
        ("uv.lock", "soupsieve", "4.0.0"),
        ("uv.lock", "wcmatch", "13.0"),
        # GHSA-6g5v-v6mm-qqfv, GHSA-pr9m-xfj5-j534 and more: fixed in 1.112.9.
        ("uv.lock", "litellm", "1.112.9"),
        ("infra/litellm/uv.lock", "litellm", "1.112.9"),
        ("uv.lock", "diskcache", "5.6.4"),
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


@pytest.mark.parametrize("lock", ["uv.lock", "infra/litellm/uv.lock"])
def test_no_python_lock_installs_orjson(lock: str) -> None:
    """No orjson release fixes GHSA-x24x-6cph-g679; meteorjson carries the fixes."""
    names = {
        item["name"] for item in tomllib.loads((ROOT / lock).read_text())["package"]
    }
    assert "orjson" not in names and "meteorjson" in names


def test_every_hashed_image_install_leaves_out_dependencies() -> None:
    """pip would look for orjson again, which dspy and langsmith declare and the lock
    excludes, and refuse it for having no hash."""
    installs = [
        (dockerfile.parent.name, command)
        for dockerfile in (ROOT / "images").glob("*/Dockerfile")
        for command in dockerfile.read_text().replace("\\\n", " ").split(";")
        if "--require-hashes" in command
    ]
    assert {name for name, _ in installs} >= {
        "batch-runner",
        "control-plane",
        "runtime",
    }
    assert not [name for name, command in installs if "--no-deps" not in command]


def _node_locked_versions(lock: Path, package: str) -> list[str]:
    """Return every version of a package in a pnpm, npm or Bun lockfile."""
    import json

    import yaml

    if lock.name == "bun.lock":
        # Keep quoted strings intact while removing JSONC comments and trailing commas.
        string = r'("(?:\\.|[^"\\])*")'
        text = re.sub(
            string + r"|//[^\n]*|/\*.*?\*/", r"\1", lock.read_text(), flags=re.S
        )
        text = re.sub(string + r"|,(?=\s*[}\]])", r"\1", text)
        # The first field names the resolved package even under an alias.
        resolved = (
            entry[0].rpartition("@") for entry in json.loads(text)["packages"].values()
        )
        return [version for name, _, version in resolved if name == package]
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


BUN_LOCK = """{
  "lockfileVersion": 2, // Bun text lock
  "workspaces": {
    "": {
      "dependencies": {
        "eslint": "9.39.5",
        "spawn": "npm:cross-spawn@7.0.5",
      },
    },
  },
  "packages": {
    "cross-spawn": ["cross-spawn@7.1.2", "", { "dependencies": { "which": "2" } }, "s"],
    "eslint": ["eslint@9.39.5", "", { "dependencies": { "cross-spawn": "^7" } }, "s"],
    "eslint/cross-spawn": ["cross-spawn@7.0.6", "", {}, "s"],
    "spawn": ["cross-spawn@7.0.5", "https://registry.npmjs.org/", {}, "s"], /* alias */
  }
}
"""


def test_a_bun_lock_shows_every_copy_of_a_package(tmp_path: Path) -> None:
    """A patched copy at the top cannot hide a vulnerable nested or aliased one."""
    lock = tmp_path / "bun.lock"
    lock.write_text(BUN_LOCK)
    versions = _node_locked_versions(lock, "cross-spawn")
    assert sorted(versions) == ["7.0.5", "7.0.6", "7.1.2"]
    assert _node_locked_versions(lock, "spawn") == []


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
        ("web/pnpm-lock.yaml", "next", "16.4.5", True),
        ("ramp-up/pnpm-lock.yaml", "next", "16.4.5", True),
        ("web/pnpm-lock.yaml", "sharp", "0.35.5", False),
        ("ramp-up/pnpm-lock.yaml", "sharp", "0.35.5", False),
        ("landing/pnpm-lock.yaml", "sharp", "0.35.5", True),
        ("web/pnpm-lock.yaml", "tinypool", "2.2.0", False),
        ("services/zero/package-lock.json", "tinypool", "2.2.0", False),
        ("landing/pnpm-lock.yaml", "tinypool", "2.2.0", False),
        ("ramp-up/pnpm-lock.yaml", "seroval", "1.6.11", False),
        ("ramp-up/pnpm-lock.yaml", "dompurify", "3.5.0", True),
        ("motion/pnpm-lock.yaml", "zod", "4.6.6", True),
        ("web/pnpm-lock.yaml", "zod", "4.6.6", True),
        ("services/zero/package-lock.json", "zod", "4.6.6", True),
        # Dependabot 2026-12-22: okf/research/dependabot-2026-12-22.md.
        # Review finding declined: uuid and minimatch need no per-major override below,
        # as each lock holds one major of them (okf/runbooks/aikido-findings.md).
        ("ramp-up/pnpm-lock.yaml", "zod", "4.6.6", True),
        ("ramp-up/pnpm-lock.yaml", "@xmldom/xmldom", "0.9.12", True),
        ("ramp-up/pnpm-lock.yaml", "katex", "0.18.2", True),
        ("ramp-up/pnpm-lock.yaml", "minimatch", "11.0.8", True),
        ("ramp-up/pnpm-lock.yaml", "parse5", "8.1.1", False),
        ("landing/pnpm-lock.yaml", "css-what", "8.1.0", True),
        ("landing/pnpm-lock.yaml", "domutils", "4.1.0", True),
        ("web/pnpm-lock.yaml", "es-toolkit", "1.53.1", False),
        ("ramp-up/pnpm-lock.yaml", "es-toolkit", "1.53.1", False),
        ("motion/pnpm-lock.yaml", "postcss-selector-parser", "7.1.8", False),
        ("landing/pnpm-lock.yaml", "uuid", "11.1.1", True),
        ("web/pnpm-lock.yaml", "uuid", "11.1.1", True),
        ("services/zero/package-lock.json", "uuid", "11.1.1", True),
        ("landing/pnpm-lock.yaml", "ws", "8.23.0", False),
        ("motion/pnpm-lock.yaml", "ws", "8.23.0", False),
        ("web/pnpm-lock.yaml", "ws", "8.23.0", False),
        ("services/zero/package-lock.json", "ws", "8.23.0", False),
        ("web/pnpm-lock.yaml", "systeminformation", "5.33.16", False),
        ("services/zero/package-lock.json", "systeminformation", "5.33.16", False),
        ("motion/pnpm-lock.yaml", "terser", "5.51.3", False),
        # GHSA-p4f5-76q4-ffq7 reopens on 8.3.0, so 8.2.5 is no floor for the 8.x line.
        ("web/pnpm-lock.yaml", "vite", "8.3.7", False),
        # STA-260: GHSA-ghv9-86vm-4v8m, GHSA-m6qr-m48x-3xhh, GHSA-w3gc-668g-rf8f;
        # 7.1.2 also fixes 7.1.0's %~dp0 bug (Dave approved <14d 2026-12-02).
        ("motion/pnpm-lock.yaml", "cross-spawn", "7.1.2", False),
        ("web/pnpm-lock.yaml", "cross-spawn", "7.1.2", False),
        ("ramp-up/pnpm-lock.yaml", "cross-spawn", "7.1.2", False),
        ("landing/pnpm-lock.yaml", "cross-spawn", "7.1.2", False),
        ("services/zero/package-lock.json", "cross-spawn", "7.1.2", False),
        ("scripts/polling_guard/parser/bun.lock", "cross-spawn", "7.1.2", False),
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


# A package locked on several majors gets a floor per major, so an affected copy on one
# line cannot pass on another line's minimum.
MAJOR_FLOORS = {
    "undici": {7: Version("7.30.1"), 8: Version("8.12.2")},
    "brace-expansion": {1: Version("1.1.21"), 5: Version("5.0.12")},
    "fast-uri": {3: Version("3.1.9"), 4: Version("4.2.3")},
    # 7.1.4 drops rimraf, which locked vulnerable glob 10 and minimatch 9.
    "gaxios": {7: Version("7.1.4"), 8: Version("8.0.0")},
    # No open advisory covers minimatch 3.x; its row keeps the copy ESLint locks.
    "minimatch": {3: Version("3.1.5"), 11: Version("11.0.8")},
    "semver": {6: Version("6.3.2"), 7: Version("7.8.6")},
}
LOCK_MAJORS = {
    ("web/pnpm-lock.yaml", "undici"): (7, 8),
    ("services/zero/package-lock.json", "undici"): (7,),
    ("landing/pnpm-lock.yaml", "undici"): (7, 8),
    ("web/pnpm-lock.yaml", "brace-expansion"): (1, 5),
    ("web/pnpm-lock.yaml", "fast-uri"): (3, 4),
    ("landing/pnpm-lock.yaml", "fast-uri"): (3, 4),
    ("web/pnpm-lock.yaml", "gaxios"): (7,),
    ("landing/pnpm-lock.yaml", "gaxios"): (7,),
    ("services/zero/package-lock.json", "gaxios"): (7, 8),
    ("web/pnpm-lock.yaml", "minimatch"): (3, 11),
    ("scripts/polling_guard/parser/bun.lock", "minimatch"): (3, 11),
    ("web/pnpm-lock.yaml", "semver"): (6, 7),
    ("landing/pnpm-lock.yaml", "semver"): (7,),
    ("motion/pnpm-lock.yaml", "semver"): (6, 7),
    ("ramp-up/pnpm-lock.yaml", "semver"): (7,),
    ("scripts/polling_guard/parser/bun.lock", "semver"): (7,),
}
OVERRIDE_MAJORS = {
    ("web/pnpm-lock.yaml", "undici"): (7,),
    ("services/zero/package-lock.json", "undici"): (7,),
    ("landing/pnpm-lock.yaml", "undici"): (7, 8),
    ("web/pnpm-lock.yaml", "gaxios"): (7,),
    ("services/zero/package-lock.json", "gaxios"): (7,),
    ("landing/pnpm-lock.yaml", "gaxios"): (7,),
    ("motion/pnpm-lock.yaml", "semver"): (7,),
}


@pytest.mark.parametrize(
    "lock,package,major",
    [
        (lock, package, major)
        for (lock, package), majors in LOCK_MAJORS.items()
        for major in majors
    ],
)
def test_node_major_security_floor(lock: str, package: str, major: int) -> None:
    """Require every shipped copy of each affected major to be patched."""
    floors = MAJOR_FLOORS[package]
    all_versions = _node_locked_versions(ROOT / lock, package)
    assert all_versions, f"{package} missing from {lock}"
    assert all(Version(version).major in floors for version in all_versions), (
        lock,
        all_versions,
    )
    versions = [Version(version) for version in all_versions]
    assert any(version.major == major for version in versions), (
        lock,
        major,
        versions,
    )
    assert all(version >= floors[version.major] for version in versions), (
        lock,
        versions,
    )


@pytest.mark.parametrize(
    "nested_version,rejected", [("8.0.0", True), ("8.12.2", False)]
)
def test_undici_floor_checks_nested_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested_version: str, rejected: bool
) -> None:
    """Check nested newer-major copies against their own security floor."""
    import json

    lock = tmp_path / "services/zero/package-lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps(
            {
                "name": "zero",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {"name": "zero", "dependencies": {"undici": "7.30.1"}},
                    "node_modules/undici": {"version": "7.30.1"},
                    "node_modules/example": {
                        "version": "1.0.0",
                        "dependencies": {"undici": nested_version},
                    },
                    "node_modules/example/node_modules/undici": {
                        "version": nested_version
                    },
                },
            }
        )
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)

    if rejected:
        with pytest.raises(AssertionError):
            test_node_major_security_floor(
                "services/zero/package-lock.json", "undici", 7
            )
    else:
        test_node_major_security_floor("services/zero/package-lock.json", "undici", 7)


@pytest.mark.parametrize("lock,package", OVERRIDE_MAJORS)
def test_node_major_scoped_overrides(lock: str, package: str) -> None:
    """Keep corrective overrides major scoped and above their floors."""
    import json

    manifest = (ROOT / lock).with_name("package.json")
    document = json.loads(manifest.read_text())
    overrides = (
        document.get("overrides", {})
        if lock.endswith(("package-lock.json", "bun.lock"))
        else document.get("pnpm", {}).get("overrides", {})
    )
    actual_overrides = {
        selector: version
        for selector, version in overrides.items()
        if selector == package or selector.startswith(f"{package}@")
    }
    expected_selectors = {
        f"{package}@^{major}" for major in OVERRIDE_MAJORS[lock, package]
    }
    assert set(actual_overrides) == expected_selectors, (manifest, actual_overrides)
    for selector, version in actual_overrides.items():
        major = int(selector.removeprefix(f"{package}@^"))
        pinned = Version(version)
        assert pinned.major == major and pinned >= MAJOR_FLOORS[package][major], (
            manifest,
            selector,
            version,
        )


def test_bun_major_overrides_live_in_the_sibling_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bun reads scoped overrides from the top level even during a migration."""
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setitem(OVERRIDE_MAJORS, ("bun.lock", "undici"), (7, 8))
    manifest = tmp_path / "package.json"
    manifest.write_text('{"overrides":{"undici@^7":"7.30.1","undici@^8":"8.12.3"}}')
    test_node_major_scoped_overrides("bun.lock", "undici")
    manifest.write_text(
        '{"pnpm":{"overrides":{"undici@^7":"7.30.1","undici@^8":"8.12.3"}}}'
    )
    with pytest.raises(AssertionError):
        test_node_major_scoped_overrides("bun.lock", "undici")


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
    return scanned_files(ROOT, SCANS["images"], untracked=False)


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


def test_plugin_run_build_uses_the_web_pnpm_integrity_pin() -> None:
    """Require the shared Corepack locator and cache in the plugin image."""
    from ge_core.plugin_exec import SANDBOX_COREPACK_HOME

    manifest = ROOT / "web/package.json"
    locator = json.loads(manifest.read_text())["packageManager"]
    assert re.fullmatch(r"pnpm@\d+\.\d+\.\d+\+sha512\.[0-9a-f]{128}", locator)
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    env_match = re.search(r"^ENV COREPACK_HOME=(\S+)$", dockerfile, re.M)
    assert env_match is not None and env_match.group(1) == SANDBOX_COREPACK_HOME
    assert "source=pnpm-package.json,target=/opt/pnpm-package.json" in dockerfile
    assert 'require("/opt/pnpm-package.json").packageManager' in dockerfile
    install_idx = dockerfile.index('corepack install --global "$pnpm_release"')
    assert env_match.start() < install_idx
    chmod_idx = dockerfile.index('chmod -R a+rX "$COREPACK_HOME"')
    assert install_idx < chmod_idx < dockerfile.index("pnpm --version")


def test_plugin_run_build_preinstalls_python_version_pin() -> None:
    """Require the plugin image to install `.python-version` into the shared uv dir."""
    # Review (STA-342), shown invalid: drift contract between plugin_exec's constant
    # and the Dockerfile (mirrors the pnpm pin check above).
    from ge_core.plugin_exec import SANDBOX_UV_PYTHON_INSTALL_DIR

    pin = (ROOT / ".python-version").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    env_match = re.search(r"^ENV UV_PYTHON_INSTALL_DIR=(\S+)$", dockerfile, re.M)
    assert env_match is not None and env_match.group(1) == SANDBOX_UV_PYTHON_INSTALL_DIR
    assert "source=.python-version,target=/opt/python-version" in dockerfile
    assert "tr -d '\\r' < /opt/python-version" in dockerfile
    install_idx = dockerfile.index(
        'uv python install --no-bin --no-cache "$python_version"'
    )
    assert env_match.start() < install_idx
    chmod_idx = dockerfile.index('chmod -R a+rX "$UV_PYTHON_INSTALL_DIR"')
    find_idx = dockerfile.index(
        'UV_OFFLINE=1 uv python find --no-project --managed-python "$python_version"'
    )
    assert install_idx < chmod_idx < find_idx


def test_plugin_run_build_provisions_pinned_bun() -> None:
    """Require the plugin image to install `.bun-version` onto `SANDBOX_PATH`."""
    from ge_core.plugin_exec import SANDBOX_PATH

    pin = (ROOT / ".bun-version").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin
    assert "/usr/local/bin" in SANDBOX_PATH.split(":")
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    assert "FROM ${BASE} AS bun" in dockerfile
    stage = dockerfile.split("FROM ${BASE} AS bun", 1)[1].split("\nFROM ${BASE}", 1)[0]
    assert "ARG TARGETARCH" in stage
    assert (
        "COPY .bun-version images/web/fetch_bun.py images/web/bun-releases.json /build/"
        in stage
    )
    assert (
        "RUN python3 /build/fetch_bun.py /build/.bun-version "
        "/build/bun-releases.json /opt/bun" in stage
    )
    copy_idx = dockerfile.index("COPY --from=bun /opt/bun /usr/local")
    assert copy_idx < dockerfile.index("bun --version")
    assert copy_idx < dockerfile.index("bunx --version")


@pytest.mark.parametrize(
    ("contents", "status"),
    [
        ("", 1),
        ("3.13\n", 1),
        ("3.13.0rc1\n", 1),
        ("3.99.0 \n", 1),
        ("3.13\n.12\n", 1),
        ("3.99.0\n3.99.1\n", 1),
        ("3.99.0\n", 0),
        ("3.99.0\r\n", 0),
    ],
)
def test_plugin_run_validates_python_version_pin(
    tmp_path: Path, contents: str, status: int
) -> None:
    """Run the image's `.python-version` reader and guard on valid and bad files."""
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    lines = dockerfile.splitlines()
    read_cmd = next(
        line.strip().removesuffix("; \\")
        for line in lines
        if "python_version=" in line and "/opt/python-version" in line
    )
    guard_cmd = next(
        line.strip().removesuffix("; \\")
        for line in lines
        if '"$python_version" | grep' in line
    )
    pin_file = tmp_path / "python-version"
    pin_file.write_bytes(contents.encode())
    script = f"{read_cmd.replace('/opt/python-version', str(pin_file))}\n{guard_cmd}\n"
    result = subprocess.run(
        ["/bin/sh", "-ec", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == status, result.stderr
    if status != 0:
        assert "invalid .python-version" in result.stderr


def test_plugin_run_uv_python_dir_runs_read_only_across_homes(tmp_path: Path) -> None:
    """Read-only `UV_PYTHON_INSTALL_DIR` serves another `HOME` offline; unset fails."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not installed locally")
    pin = (ROOT / ".python-version").read_text().strip()
    probe = subprocess.run(
        [uv, "python", "find", "--no-project", "--managed-python", pin],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        # Review (STA-342), shown invalid: uv runs the candidate binary to probe
        # version metadata, so this uses the host install as Corepack's test does.
        pytest.skip(
            f"uv-managed Python for .python-version ({pin}) not installed locally"
        )
    install_root = Path(probe.stdout.strip()).resolve().parents[1]
    shared = tmp_path / "uv-python"
    entry = shared / install_root.name
    entry.mkdir(parents=True)
    for child in install_root.iterdir():
        (entry / child.name).symlink_to(child)
    other_home = tmp_path / "triage-home"
    other_home.mkdir()
    entry.chmod(0o555)
    shared.chmod(0o555)
    try:
        cmd = [uv, "python", "find", "--no-project", "--managed-python", pin]
        base_env = {
            "PATH": os.path.dirname(uv) + os.pathsep + os.defpath,
            "HOME": str(other_home),
            "UV_OFFLINE": "1",
        }
        shared_run = subprocess.run(
            cmd,
            cwd=other_home,
            env={**base_env, "UV_PYTHON_INSTALL_DIR": str(shared)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert shared_run.returncode == 0, shared_run.stderr
        assert shared_run.stdout.strip().startswith(str(shared))

        missing = subprocess.run(
            cmd,
            cwd=other_home,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing.returncode != 0
    finally:
        shared.chmod(0o755)
        entry.chmod(0o755)


@pytest.mark.parametrize(
    ("locator", "status"),
    [
        ("pnpm@10.32.1", 1),
        ("pnpm@10.32.1+sha512.ab", 1),
        (f"pnpm@10.32.1+sha512.{'z' * 128}", 1),
        (f"pnpm@10.32.1+sha512.{'a' * 128}", 0),
    ],
)
def test_plugin_run_validates_pnpm_integrity(locator: str, status: int) -> None:
    """Run the image's shell guard against valid, missing and malformed digests."""
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    command = next(
        line.strip().removesuffix("; \\")
        for line in dockerfile.splitlines()
        if '"$pnpm_release" | grep' in line
    )
    result = subprocess.run(
        ["/bin/sh", "-ec", f"pnpm_release=$1\n{command}", "pnpm-pin", locator],
        capture_output=True,
        check=False,
    )
    assert result.returncode == status, result.stderr


class _OfflineCorepack(NamedTuple):
    """Result and paths from running the image's `corepack install` offline."""

    release: str
    locator: str
    expected: str
    digest: str
    url: str
    cache: Path
    env: dict[str, str]
    result: subprocess.CompletedProcess[str]


def _install_offline_corepack(tmp_path: Path, *, matching: bool) -> _OfflineCorepack:
    """Run the image's `corepack install` against an offline pnpm tarball."""
    release = (ROOT / ".nvmrc").read_text().strip()
    data = Path(
        os.environ.get("MISE_DATA_DIR")
        or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "mise"
    )
    node = data / "installs/node" / release / "bin/node"
    if not node.is_file() and (installed := shutil.which("node")):
        node = Path(installed).resolve()
    corepack = node.with_name("corepack")
    if not node.is_file() or not corepack.is_file():
        pytest.skip(f"Node {release} with bundled Corepack is not installed locally")
    installed_version = subprocess.check_output([node, "--version"], text=True).strip()
    if installed_version != f"v{release}":
        pytest.skip(
            f"Bundled Corepack belongs to {installed_version}, not Node {release}"
        )
    version = (
        json.loads((ROOT / "web/package.json").read_text())["packageManager"]
        .split("@", 1)[1]
        .split("+", 1)[0]
    )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as files:
        for name, contents in {
            "package.json": json.dumps(
                {"name": "pnpm", "version": version, "bin": {"pnpm": "bin/pnpm.cjs"}}
            ),
            "bin/pnpm.cjs": "process.stdout.write('fixture pnpm\\n');\n",
        }.items():
            member = tarfile.TarInfo(f"package/{name}")
            member.size = len(contents.encode())
            files.addfile(member, io.BytesIO(contents.encode()))
    package = tmp_path / "pnpm.tgz"
    package.write_bytes(archive.getvalue())
    digest = hashlib.sha512(package.read_bytes()).hexdigest()
    expected = digest if matching else "0" * 128
    locator = f"pnpm@{version}+sha512.{expected}"
    shim = tmp_path / "offline.cjs"
    shim.write_text(
        "const fs = require('node:fs');\n"
        "fs.writeFileSync(process.env.TEST_ARGS, JSON.stringify({\n"
        "  node: process.versions.node, args: process.argv.slice(2)\n"
        "}));\n"
        "require('node:net').Socket.prototype.connect = () => {\n"
        "  throw new Error('External sockets forbidden in offline Corepack test');\n"
        "};\n"
        "globalThis.fetch = async (input) => {\n"
        "  fs.appendFileSync(process.env.TEST_REQUESTS, String(input) + '\\n');\n"
        "  if (String(input) !== process.env.TEST_URL)\n"
        "    throw new Error('Unexpected offline Corepack request: ' + input);\n"
        "  if (process.env.TEST_FAIL_FETCH === '1')\n"
        "    throw new Error('Network disabled after install: ' + input);\n"
        "  return new Response(fs.readFileSync(process.env.TEST_PACKAGE));\n"
        "};\n"
    )
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    command = next(
        line.strip().removesuffix("; \\")
        for line in dockerfile.splitlines()
        if line.strip().startswith("corepack install ")
    )
    url = f"https://registry.npmjs.org/pnpm/-/pnpm-{version}.tgz"
    cache = tmp_path / "corepack"
    env = {
        "PATH": os.defpath,
        "COREPACK_HOME": str(cache),
        "COREPACK_DEFAULT_TO_LATEST": "0",
        "COREPACK_ENV_FILE": "0",
        "TEST_NODE": str(node),
        "TEST_COREPACK": str(corepack.resolve()),
        "TEST_SHIM": str(shim),
        "TEST_ARGS": str(tmp_path / "args.json"),
        "TEST_REQUESTS": str(tmp_path / "requests"),
        "TEST_PACKAGE": str(package),
        "TEST_URL": url,
    }
    result = subprocess.run(
        [
            "/bin/sh",
            "-ec",
            "corepack() {\n"
            '  "$TEST_NODE" --require "$TEST_SHIM" "$TEST_COREPACK" "$@"\n'
            "}\n"
            f"pnpm_release=$1\n{command}",
            "pnpm-install",
            locator,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return _OfflineCorepack(
        release=release,
        locator=locator,
        expected=expected,
        digest=digest,
        url=url,
        cache=cache,
        env=env,
        result=result,
    )


@pytest.mark.parametrize("matching", [True, False], ids=["matching", "wrong-hash"])
def test_plugin_run_corepack_checks_downloaded_pnpm_integrity(
    tmp_path: Path, matching: bool
) -> None:
    """Run the image's install command through bundled Corepack with offline bytes."""
    run = _install_offline_corepack(tmp_path, matching=matching)
    result, cache = run.result, run.cache
    output = result.stdout + result.stderr
    (tmp_path / "corepack-output.txt").write_text(output)
    assert json.loads((tmp_path / "args.json").read_text()) == {
        "node": run.release,
        "args": ["install", "--global", run.locator],
    }
    assert (tmp_path / "requests").read_text().splitlines() == [run.url]
    if matching:
        assert result.returncode == 0, result.stderr
        assert json.loads((cache / "lastKnownGood.json").read_text()) == {
            "pnpm": run.locator.removeprefix("pnpm@")
        }
    else:
        assert result.returncode != 0
        assert f"Mismatch hashes. Expected {run.expected}, got {run.digest}" in output
        assert not (cache / "lastKnownGood.json").exists()


def test_plugin_run_corepack_cache_runs_read_only_across_homes(tmp_path: Path) -> None:
    """A read-only `COREPACK_HOME` serves another `HOME` offline; unsetting it fails."""
    run = _install_offline_corepack(tmp_path, matching=True)
    assert run.result.returncode == 0, run.result.stderr
    cache, requests = run.cache, tmp_path / "requests"
    requests.write_text("")
    other_home = tmp_path / "triage-home"
    other_home.mkdir()
    nodes = [cache, *cache.rglob("*")]
    for entry in reversed(nodes):
        entry.chmod(0o555 if entry.is_dir() else 0o444)
    try:
        base_env = {**run.env, "HOME": str(other_home), "TEST_FAIL_FETCH": "1"}
        cmd = [
            base_env["TEST_NODE"],
            "--require",
            base_env["TEST_SHIM"],
            base_env["TEST_COREPACK"],
            "pnpm",
            "--version",
        ]
        shared = subprocess.run(
            cmd,
            cwd=other_home,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert shared.returncode == 0, shared.stderr
        assert shared.stdout.strip() == "fixture pnpm"
        assert requests.read_text() == ""

        no_shared_env = {k: v for k, v in base_env.items() if k != "COREPACK_HOME"}
        missing = subprocess.run(
            cmd,
            cwd=other_home,
            env=no_shared_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing.returncode != 0
    finally:
        for entry in nodes:
            entry.chmod(0o755 if entry.is_dir() else 0o644)


def test_the_zero_client_and_zero_cache_are_one_version() -> None:
    """Require the same exact Zero pin in both clients, the cache and its image."""
    pins = {
        "web/package.json": _node_manifest_pins(ROOT / "web/package.json", ZERO),
        "landing/package.json": _node_manifest_pins(
            ROOT / "landing/package.json", ZERO
        ),
        "services/zero/package.json": _node_manifest_pins(
            ROOT / "services/zero/package.json", ZERO
        ),
        "web/pnpm-lock.yaml": _node_locked_versions(ROOT / "web/pnpm-lock.yaml", ZERO),
        "landing/pnpm-lock.yaml": _node_locked_versions(
            ROOT / "landing/pnpm-lock.yaml", ZERO
        ),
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


def _zero_dependabot_updates() -> list[dict]:
    """Dependabot's update entries that cover /services/zero."""
    import yaml

    updates = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())["updates"]
    return [
        u
        for u in updates
        if "/services/zero" in u.get("directories", [u.get("directory")])
    ]


def test_npm_locks_keep_the_libc_of_each_linux_binding() -> None:
    """npm 10 writes no `libc` into a lock, and a musl image then installs the glibc
    binding beside its own (PR 1582); each `-gnu` or `-musl` Linux binding names it."""
    locks = scanned_files(ROOT, SCANS["npm_locks"], untracked=False)
    missing = [
        f"{lock.relative_to(ROOT)}: {key}"
        for lock in locks
        for key, entry in json.loads(lock.read_text())["packages"].items()
        if re.search(r"-(gnu|musl)$", key)
        and "linux" in entry.get("os", [])
        and not entry.get("libc")
    ]
    assert locks and not missing, missing


def test_services_zero_package_manager_keeps_libc_in_dependabot_locks() -> None:
    """Dependabot uses packageManager's npm for lock rewrites; npm before 11.11.0
    drops each Linux binding's `libc` (npm/cli #8514, PR #9025), so pin it or newer."""
    manifest = json.loads((ROOT / "services/zero/package.json").read_text())
    locator = manifest["packageManager"]
    assert locator.startswith("npm@"), locator
    assert Version(locator.removeprefix("npm@")) >= Version("11.11.0"), locator


def test_dependabot_moves_both_zero_pins_in_one_pull_request() -> None:
    """One npm update spans /web, /landing and /services/zero and groups Zero, so a Zero
    bump never reaches a client alone; the base image tag moves by hand in that PR."""
    (npm,) = _zero_dependabot_updates()
    assert npm["package-ecosystem"] == "npm"
    assert {"/web", "/landing"} <= set(npm["directories"])
    assert npm["groups"]["zero"] == {"patterns": [ZERO], "group-by": "dependency-name"}
    # No digest check: launcher.ts runs zero-cache from /app/node_modules, installed
    # from this lockfile, so a stale base digest changes only the runtime under it and
    # cannot serve an older sync protocol than the npm pin (review, #1214).
    assert npm["cooldown"]["default-days"] == 7


def test_services_zero_runs_the_postgres_driver_zero_pins() -> None:
    """@rocicorp/zero pins postgres exactly, so services/zero locks that one driver and
    Dependabot leaves postgres to the Zero bump (2026-10-26, #1206)."""
    import json

    lock = ROOT / "services/zero/package-lock.json"
    zero = json.loads(lock.read_text())["packages"][f"node_modules/{ZERO}"]
    wanted = zero["dependencies"]["postgres"]
    manifest = ROOT / "services/zero/package.json"
    move = f"move services/zero's postgres pin to {wanted}, the version {ZERO} pins"
    assert _node_manifest_pins(manifest, "postgres") == [wanted], move
    assert _node_locked_versions(lock, "postgres") == [wanted], move
    (npm,) = _zero_dependabot_updates()
    assert {"dependency-name": "postgres"} in npm.get("ignore", [])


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


# 0.13.4 drops uv's bundled emSign root; 0.13.5 also rejects the compromised keys.
UV_FLOOR = "0.13.5"
# uv's image tag, release download and pip pin; setup-uv steps are read as YAML.
UV_PIN = re.compile(
    r"astral-sh/uv:(\d+\.\d+\.\d+)"
    r"|astral-sh/uv/releases/download/(\d+\.\d+\.\d+)/"
    r"|(?<![\w-])uv==(\d+\.\d+\.\d+)"
)


# A setup-uv step with no version installs uv's latest release, never below UV_FLOOR,
# so it adds no pin here (review finding on PR 1210, answered there).
def _setup_uv_versions(text: str) -> list[str]:
    """The `version:` of each astral-sh/setup-uv step in a workflow."""
    import yaml

    found: list[str] = []
    stack = [yaml.safe_load(text)]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            if str(node.get("uses", "")).startswith("astral-sh/setup-uv@"):
                version = (node.get("with") or {}).get("version")
                found += [str(version)] if version is not None else []
            stack.extend(reversed(list(node.values())))
    return found


def _uv_pins() -> dict[str, list[str]]:
    """Every uv version pinned in a tracked Dockerfile, shell script or workflow."""
    pins: dict[str, list[str]] = {}
    for path in scanned_files(ROOT, SCANS["uv_pins"], untracked=False):
        p = path.relative_to(ROOT).as_posix()
        text = path.read_text()
        found = ["".join(m) for m in UV_PIN.findall(text)]
        if p.startswith(".github/workflows/"):
            found += _setup_uv_versions(text)
        if found:
            pins[p] = found
    return pins


def _uv_pin_problems(pins: dict[str, list[str]]) -> list[str]:
    """What is wrong with a set of uv pins: two versions, or one below the floor."""
    versions = sorted({v for found in pins.values() for v in found}, key=Version)
    problems = [f"uv pins disagree: {pins}"] if len(versions) > 1 else []
    floor = Version(UV_FLOOR)
    return problems + [
        f"uv {v} is below {UV_FLOOR}" for v in versions if Version(v) < floor
    ]


def test_every_uv_pin_is_one_version_at_the_floor() -> None:
    """A uv bump that misses a file, or a pin below the eMudhra fix, fails here."""
    pins = _uv_pins()
    assert pins and not _uv_pin_problems(pins), _uv_pin_problems(pins)


@pytest.mark.parametrize("version,accepted", [("0.13.4", False), ("0.13.5", True)])
def test_the_uv_floor_is_the_release_that_rejects_the_keys(
    version: str, accepted: bool
) -> None:
    """0.13.4 only drops the root; the floor is 0.13.5, which also rejects the keys."""
    assert (not _uv_pin_problems({"Dockerfile": [version]})) is accepted


@pytest.mark.parametrize(
    "text,version",
    [
        ("FROM ghcr.io/astral-sh/uv:0.13.5@sha256:ab AS uv", "0.13.5"),
        ("COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv", "0.13.5"),
        (
            "  https://github.com/astral-sh/uv/releases/download/0.13.5/uv.tar.gz",
            "0.13.5",
        ),
        ("RUN pip install --no-cache-dir uv==0.13.5 \\", "0.13.5"),
        ("RUN pip install pytest-uv==1.0.0", None),
    ],
)
def test_the_uv_pin_matcher_sees_every_form(text: str, version: str | None) -> None:
    """Each image, download and pip pin form is read; `pytest-uv==` is not uv."""
    assert ["".join(m) for m in UV_PIN.findall(text)] == ([version] if version else [])


APT_CA_REFRESH = "install --no-install-recommends -y ca-certificates"


@pytest.mark.parametrize(
    "dockerfile,release_arg,refresh",
    [
        (
            "images/web/Dockerfile",
            "GE_APT_PLAN_SHA256",
            '/bin/sh /opt/ge-apt.sh install "$GE_APT_PLAN_SHA256" $GE_APT_PACKAGES',
        ),
        (
            "images/runtime/Dockerfile",
            "GE_APT_PLAN_SHA256",
            '/bin/sh /opt/ge-apt.sh install "$GE_APT_PLAN_SHA256" $GE_APT_PACKAGES',
        ),
        ("images/verifier/Dockerfile", "IMAGE_VERSION", APT_CA_REFRESH),
        (
            "services/zero/Dockerfile",
            "GE_APK_SHA256_CA_CERTIFICATES_BUNDLE",
            "apk fetch --no-cache --stdout ca-certificates-bundle",
        ),
    ],
)
def test_the_ca_refresh_uses_the_resolved_release_input(
    dockerfile: str, release_arg: str, refresh: str
) -> None:
    """The CA bundle layer follows the argument for a new release or package plan."""
    final = (ROOT / dockerfile).read_text().rsplit("\nFROM ", 1)[1]
    arg = final.find(f"\nARG {release_arg}")
    install = final.find(refresh)
    assert 0 <= arg < install, (dockerfile, arg, install)


INDENTED_STEPS = """jobs:
  test:
    steps:
      - uses: astral-sh/setup-uv@e586 # v5
        with:
          enable-cache: true
      - uses: actions/setup-node@abc
        with:
          version: 1.2.3
      - uses: astral-sh/setup-uv@e586
        with:
          version: 0.13.5
"""


def test_a_setup_uv_step_reads_only_its_own_version() -> None:
    """An indented setup-uv step with no `version:` never takes the next step's."""
    assert _setup_uv_versions(INDENTED_STEPS) == ["0.13.5"]


@pytest.mark.parametrize(
    "text,versions",
    [
        (
            '- uses: astral-sh/setup-uv@e586 # v5\n  with:\n    version: "0.13.5"\n',
            ["0.13.5"],
        ),
        ("- uses: astral-sh/setup-uv@e586\n  with:\n    version: 0.13.5\n", ["0.13.5"]),
        ('- uses: astral-sh/setup-uv@e586\n- uses: x\n  with:\n    version: "1"\n', []),
    ],
)
def test_the_setup_uv_reader_sees_every_form(text: str, versions: list[str]) -> None:
    """Quoted and unquoted versions are read; another step's `version:` is not."""
    assert _setup_uv_versions(text) == versions


def test_local_temporal_is_the_cli_the_vm_pins() -> None:
    """`mise run temporal` needs the `temporal` CLI, at the version the VM installs."""
    tools = tomllib.loads((ROOT / "mise.toml").read_text())["tools"]
    release = tomllib.loads((ROOT / "infra/temporal/release.toml").read_text())
    assert tools.get("aqua:temporalio/cli") == release["temporal_cli"]["version"]
    locked = tomllib.loads((ROOT / "mise.lock").read_text())["tools"]
    assert [entry["version"] for entry in locked["aqua:temporalio/cli"]] == [
        release["temporal_cli"]["version"]
    ]
    linux = locked["aqua:temporalio/cli"][0]["platforms.linux-x64"]
    assert linux["checksum"] == "sha256:" + release["temporal_cli"]["sha256"]
    assert linux["url"] == release["temporal_cli"]["url"]
    mac = locked["aqua:temporalio/cli"][0]["platforms.macos-arm64"]
    assert mac["url"] == release["temporal_cli"]["url"].replace(
        "linux_amd64", "darwin_arm64"
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", mac["checksum"])
    assert mac["checksum"] != linux["checksum"]
    assert "temporal" not in locked


def test_hosted_image_temporal_is_the_cli_the_vm_pins() -> None:
    """The control-plane image bakes in `temporal-dev.sh`'s CLI, so it is the VM's."""
    script = (ROOT / "scripts/temporal-dev.sh").read_text()
    release = tomllib.loads((ROOT / "infra/temporal/release.toml").read_text())
    version = re.search(r'^readonly VERSION="([^"]+)"$', script, re.M)
    assert version and version[1] == release["temporal_cli"]["version"]
    amd64 = re.search(
        r'amd64\)\n\s+readonly ARCH="amd64"\n\s+readonly EXPECTED="(\w+)"', script
    )
    assert amd64 and amd64[1] == release["temporal_cli"]["sha256"]
