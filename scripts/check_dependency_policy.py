#!/usr/bin/env python3
"""Enforce exact direct pins and package-manager release cooldowns."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PYTHON_COOLDOWN = "1 week"
PNPM_COOLDOWN_MINUTES = 7 * 24 * 60
BUN_COOLDOWN_SECONDS = PNPM_COOLDOWN_MINUTES * 60
IGNORED_PARTS = {".git", ".next", ".venv", ".worktrees", "node_modules"}
DEPENDENCY_SECTIONS = ("dependencies", "optionalDependencies", "devDependencies")
EXACT_PYTHON = re.compile(r"^[A-Za-z0-9_.-]+(?:\[[^]]+\])?==[^,;\s*]+(?:\s*;.+)?$")
PINNED_GIT = re.compile(r"^.+\s@\sgit\+https://[^@]+@[0-9a-f]{40}(?:#.*)?$")
EXACT_NODE = re.compile(r"^(?:npm:[^@]+@)?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
EXACT_PACKAGE_MANAGER = re.compile(
    r"^(?:pnpm|npm)@\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+sha512\.[0-9a-f]{128})?$"
)
# A release version, prerelease suffix included, as it appears inside a download URL.
SEMVER = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]*[0-9A-Za-z])?")
# Strings and heredocs are read before comments, so `//` in a URL is never a comment.
HCL_TOKEN = re.compile(
    r"(?P<heredoc><<-?(?P<tag>\w+)\n.*?^[ \t]*(?P=tag)[ \t]*$)"
    r'|(?P<string>"(?:\\.|[^"\\\n])*")'
    r"|(?P<comment>/\*.*?\*/|#[^\n]*|//[^\n]*)"
    r"|(?P<token>[{}=]|[A-Za-z_][\w-]*|\S)",
    re.DOTALL | re.MULTILINE,
)
RFC3339_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _repository_files(root: Path, name: str) -> list[Path] | None:
    """Only files git tracks: the gate polices committed source, never ignored
    or untracked runtime data (`.ge-data` bundles, a vendored `.harbor`)."""
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", name, f"**/{name}"],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None  # not a git work tree (the tests' bare directories)
    return [root / item for item in listed.stdout.decode().split("\0") if item]


def _files(root: Path, name: str) -> list[Path]:
    candidates = _repository_files(root, name)
    if candidates is None:
        candidates = list(root.rglob(name))
    return sorted(
        path
        for path in candidates
        if path.is_file()
        and not IGNORED_PARTS.intersection(path.relative_to(root).parts)
    )


def _python_dependencies(document: dict[str, Any]) -> list[str]:
    dependencies = list(document.get("project", {}).get("dependencies", []))
    for values in document.get("project", {}).get("optional-dependencies", {}).values():
        dependencies.extend(values)
    for values in document.get("dependency-groups", {}).values():
        dependencies.extend(value for value in values if isinstance(value, str))
    dependencies.extend(
        document.get("tool", {}).get("uv", {}).get("dev-dependencies", [])
    )
    dependencies.extend(document.get("build-system", {}).get("requires", []))
    return dependencies


def _python_name(requirement: str) -> str:
    return re.split(r"\[|==|\s@\s|[<>=!~;]", requirement, maxsplit=1)[0].lower()


def _check_python(root: Path, errors: list[str]) -> None:
    documents: list[tuple[Path, dict[str, Any]]] = []
    workspace_names: set[str] = set()
    for path in _files(root, "pyproject.toml"):
        document = tomllib.loads(path.read_text())
        documents.append((path, document))
        name = document.get("project", {}).get("name")
        if isinstance(name, str):
            workspace_names.add(name.lower())

    root_document = next(
        (document for path, document in documents if path == root / "pyproject.toml"),
        {},
    )
    workspace_config = root_document.get("tool", {}).get("uv", {}).get("workspace", {})
    member_patterns = workspace_config.get("members", [])
    exclude_patterns = workspace_config.get("exclude", [])
    for path, document in documents:
        relative_parent = path.parent.relative_to(root)
        inherits_root_lock = any(
            relative_parent.match(pattern) for pattern in member_patterns
        ) and not any(relative_parent.match(pattern) for pattern in exclude_patterns)
        if path != root / "pyproject.toml" and inherits_root_lock:
            continue
        relative_path = path.relative_to(root)
        uv_config = document.get("tool", {}).get("uv", {})
        if uv_config.get("exclude-newer") != PYTHON_COOLDOWN:
            errors.append(
                f'{relative_path}: [tool.uv] exclude-newer must be "{PYTHON_COOLDOWN}"'
            )
        for name, cutoff in uv_config.get("exclude-newer-package", {}).items():
            try:
                parsed = datetime.strptime(cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=UTC
                )
            except (TypeError, ValueError):
                parsed = None
            if (
                not isinstance(cutoff, str)
                or not RFC3339_UTC.fullmatch(cutoff)
                or parsed is None
                or parsed > datetime.now(UTC)
            ):
                errors.append(
                    f"{relative_path}: exclude-newer-package.{name} must be a fixed "
                    "RFC 3339 cutoff"
                )

    for path, document in documents:
        for requirement in _python_dependencies(document):
            if _python_name(requirement) in workspace_names:
                continue
            if EXACT_PYTHON.fullmatch(requirement) or PINNED_GIT.fullmatch(requirement):
                continue
            relative_path = path.relative_to(root)
            errors.append(
                f"{relative_path}: dependency is not exactly pinned: {requirement}"
            )


def _check_bun_config(path: Path, root: Path, errors: list[str]) -> None:
    """Check the install layout and cooldown beside each tracked Bun lock."""
    relative = path.relative_to(root)
    try:
        install = tomllib.loads(path.read_text()).get("install", {})
    except (OSError, ValueError) as error:
        errors.append(f"{relative}: {error}")
        return
    if not isinstance(install, dict):
        errors.append(f"{relative}: [install] must be a table")
        return
    if install.get("linker") != "isolated":
        errors.append(f'{relative}: [install] linker must be "isolated"')
    if install.get("minimumReleaseAge") != BUN_COOLDOWN_SECONDS:
        errors.append(
            f"{relative}: [install] minimumReleaseAge must be {BUN_COOLDOWN_SECONDS}"
        )


def _check_node(root: Path, errors: list[str]) -> None:
    """Check install policy, package manager versions and direct dependency pins."""
    workspace = root / "web" / "pnpm-workspace.yaml"
    match = re.search(r"(?m)^minimumReleaseAge:\s*(\d+)\s*$", workspace.read_text())
    if match is None or int(match.group(1)) != PNPM_COOLDOWN_MINUTES:
        errors.append(
            "web/pnpm-workspace.yaml: minimumReleaseAge must be "
            f"{PNPM_COOLDOWN_MINUTES}"
        )

    bun_roots = {lock.parent for lock in _files(root, "bun.lock")}
    for folder in sorted(bun_roots):
        _check_bun_config(folder / "bunfig.toml", root, errors)
    # Match images/web/fetch_bun.py's single-line pin, including CRLF checkouts.
    pin = root / ".bun-version"
    lines = pin.read_text().splitlines() if pin.is_file() else []
    pinned_bun = len(lines) == 1 and re.fullmatch(r"\d+\.\d+\.\d+", lines[0])

    for path in _files(root, "package.json"):
        document = json.loads(path.read_text())
        package_manager = document.get("packageManager")
        if "packageManager" not in document and path.parent in bun_roots:
            if not pinned_bun:
                errors.append(
                    f"{path.relative_to(root)}: .bun-version must pin an exact release"
                )
        elif not isinstance(
            package_manager, str
        ) or not EXACT_PACKAGE_MANAGER.fullmatch(package_manager):
            errors.append(
                f"{path.relative_to(root)}: packageManager is not exactly pinned: "
                f"{package_manager}"
            )
        for section in DEPENDENCY_SECTIONS:
            for name, version in document.get(section, {}).items():
                if isinstance(version, str) and (
                    EXACT_NODE.fullmatch(version)
                    or version.startswith(("workspace:", "file:", "link:"))
                    or PINNED_GIT.fullmatch(f"{name} @ {version}")
                ):
                    continue
                relative_path = path.relative_to(root)
                dependency = f"{section}.{name}"
                errors.append(
                    f"{relative_path}: {dependency} is not exactly pinned: {version}"
                )


def _terraform_required_versions(text: str) -> list[str]:
    """`required_version` values set directly in a top-level `terraform {}` block;
    comments, heredocs and every other block are ignored, as Terraform ignores them."""
    tokens = [
        match.group("string") or match.group("token")
        for match in HCL_TOKEN.finditer(text)
        if match.group("string") or match.group("token")
    ]
    versions: list[str] = []
    depth, inside = 0, False
    for index, token in enumerate(tokens):
        if token == "{":
            inside = inside or (
                depth == 0 and tokens[index - 1 : index] == ["terraform"]
            )
            depth += 1
        elif token == "}":
            depth -= 1
            inside = inside and depth > 0
        elif inside and depth == 1 and token == "required_version":
            value = tokens[index + 1 : index + 3]
            if len(value) == 2 and value[0] == "=" and value[1].startswith('"'):
                versions.append(value[1][1:-1])
    return versions


def _terraform_json_required_versions(text: str) -> list[str]:
    """`required_version` values in a `*.tf.json` file's top-level `terraform` object
    (or list of objects), which Terraform loads beside `*.tf`."""
    try:
        blocks = json.loads(text).get("terraform", [])
    except (ValueError, AttributeError):
        return []
    blocks = blocks if isinstance(blocks, list) else [blocks]
    return [
        block["required_version"]
        for block in blocks
        if isinstance(block, dict) and isinstance(block.get("required_version"), str)
    ]


def _check_terraform(root: Path, errors: list[str]) -> None:
    """Every root module (a directory committing `.terraform.lock.hcl`) requires exactly
    mise.toml's Terraform pin, so a bump is one edit there and drift fails here."""
    roots = sorted({path.parent for path in _files(root, ".terraform.lock.hcl")})
    mise = root / "mise.toml"
    pin = (
        tomllib.loads(mise.read_text()).get("tools", {}).get("terraform")
        if mise.is_file()
        else None
    )
    if not isinstance(pin, str):
        if roots:
            errors.append(
                "mise.toml: [tools].terraform must pin the version every root requires"
            )
        return
    lock = root / "mise.lock"
    tools = tomllib.loads(lock.read_text()).get("tools", {}) if lock.is_file() else {}
    # The platforms the lock already serves for every tool; Terraform needs each one.
    platforms = sorted(
        {
            key.removeprefix("platforms.")
            for entries in tools.values()
            for entry in entries
            for key in entry
            if key.startswith("platforms.")
        }
    )
    relock = (
        "run `MISE_LOCKED=0 mise lock terraform --platform "
        f"{','.join(platforms) or 'linux-x64,macos-arm64'}`"
    )
    if not platforms:
        errors.append(
            "mise.lock: no platform entries; locked mode cannot install terraform"
        )
    entry = next(
        (item for item in tools.get("terraform", []) if item.get("version") == pin),
        None,
    )
    if entry is None:
        held = ", ".join(
            str(item.get("version")) for item in tools.get("terraform", [])
        )
        errors.append(
            f'mise.lock: terraform is locked at "{held or "nothing"}", '
            f'not mise.toml\'s "{pin}"; {relock}'
        )
    else:
        for name in platforms:
            # Locked mode installs from this URL; a bare table cannot install anything.
            url = (entry.get(f"platforms.{name}") or {}).get("url")
            if not url:
                errors.append(
                    f'mise.lock: terraform "{pin}" has no {name} entry; {relock}'
                )
                continue
            # A hand-bumped `version` can leave a URL on the old release, or on none.
            named = set(SEMVER.findall(url))
            if named != {pin}:
                errors.append(
                    f'mise.lock: terraform "{pin}" {name} url names '
                    f"{', '.join(sorted(named - {pin})) or 'no version'}, not the pin; "
                    f"{relock}"
                )
    declared: set[Path] = set()
    # A child module keeps its own `>=` floor; only roots choose the binary.
    sources = [
        (path, reader)
        for pattern, reader in (
            ("*.tf", _terraform_required_versions),
            ("*.tf.json", _terraform_json_required_versions),
        )
        for path in _files(root, pattern)
        if path.parent in roots
    ]
    for path, reader in sources:
        for version in reader(path.read_text()):
            declared.add(path.parent)
            if version != f"= {pin}":
                errors.append(
                    f'{path.relative_to(root)}: required_version "{version}" must be '
                    f'"= {pin}" (mise.toml\'s terraform pin)'
                )
    for module in roots:
        if module not in declared:
            errors.append(
                f"{module.relative_to(root)}: root module must declare "
                f'required_version = "= {pin}"'
            )


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) == 2 else Path.cwd()
    errors: list[str] = []
    _check_python(root, errors)
    _check_node(root, errors)
    _check_terraform(root, errors)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("dependency policy ok: exact pins, 7-day cooldowns")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
