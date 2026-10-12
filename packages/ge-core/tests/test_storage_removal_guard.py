from __future__ import annotations

import re
import subprocess
import tomllib
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
UNOWNED_DIRS = {
    ".agents",
    ".backup",
    ".ge-data",
    ".git",
    ".notes",
    ".pytest_cache",
    ".venv",
    ".worktrees",
    "__pycache__",
    "docs",
    "node_modules",
}

FORBIDDEN = re.compile(
    r"\bS3ObjectStorage\b"
    r"|\b(?:MinIO|minio)\b"
    r"|\bGE_API_S3_[A-Z0-9_]*\b"
    r"|\bs3_(?:endpoint_url|access_key|secret_key|region)\b"
    r"|\b(?:bundle_bucket|artifact_bucket)\b"
    r"|\b(?:boto3|botocore)\b"
    r"|\bEc2[A-Z][A-Za-z]*\b"
    r"|\bGE_EC2__[A-Z0-9_]*\b"
    r"|\b(?:ec2_lane|ec2_environment|ec2_session_probe|aws_federation)\b"
)
FIXED_UV_CUTOFF = re.compile(
    r'^[A-Za-z0-9_.-]+\s*=\s*"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"\s*$'
)


def _forbidden_surface_match(line: str, toml_section: str) -> re.Match[str] | None:
    match = FORBIDDEN.search(line)
    if (
        match is not None
        and toml_section == "[tool.uv.exclude-newer-package]"
        and FIXED_UV_CUTOFF.fullmatch(line)
        and match.end() < line.index("=")
    ):
        return None
    return match


def _first_party_lock_findings(lock: dict[str, Any]) -> list[str]:
    """Forbidden names our own lock packages depend on; a third party's own needs
    (LiteLLM requires boto3 from 1.98.0) are not a surface we own."""
    findings: list[str] = []
    for package in lock.get("package", []):
        if not {"editable", "virtual"} & set(package.get("source", {})):
            continue
        groups = [package.get("dependencies", [])]
        for extra in ("optional-dependencies", "dev-dependencies"):
            groups.extend(package.get(extra, {}).values())
        for dependency in (dep for group in groups for dep in group):
            if match := FORBIDDEN.search(dependency["name"]):
                findings.append(f"uv.lock: {package['name']} -> {match.group(0)}")
    return findings


def _owned_surfaces() -> list[Path]:
    """The tracked files the platform owns: code, project files and root config."""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
        text=True,
    )
    root_patterns = (
        "compose*.yml",
        "compose*.yaml",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        "Dockerfile*",
        ".env*",
        "Makefile",
    )
    files: set[Path] = set()
    for relative_text in result.stdout.splitlines():
        relative = Path(relative_text)
        if UNOWNED_DIRS.intersection(relative.parts):
            continue
        # The code-review plugin is its own product: its skills name boto3 as a
        # finding to look for in reviewed code, not a platform dependency.
        in_plugin = relative.parts[:2] == ("packages", "plugins")
        in_code_surface = not in_plugin and (
            relative.parts[:1] in (("packages",), ("services",))
            or relative.parts[:2] in (("cli", "src"), ("cli", "tests"))
        )
        is_project_file = relative.name in {"pyproject.toml", "uv.lock"}
        is_root_surface = any(
            fnmatch(relative.name, pattern) for pattern in root_patterns
        )
        if in_code_surface or is_project_file or is_root_surface:
            path = REPO_ROOT / relative
            if path.is_file():
                files.add(path)
    files.discard(Path(__file__).resolve())
    # Third-party proxy dependencies are isolated from the application surface.
    files.discard(REPO_ROOT / "infra" / "litellm" / "uv.lock")
    return sorted(files)


def test_legacy_object_store_and_the_aws_sdk_are_gone() -> None:
    """No owned file names the old object store, the AWS SDK or the EC2 lane."""
    findings: list[str] = []
    scanned = _owned_surfaces()
    assert scanned
    assert all(
        not UNOWNED_DIRS.intersection(path.relative_to(REPO_ROOT).parts)
        for path in scanned
    )

    for path in scanned:
        if path.name == "uv.lock":
            findings.extend(_first_party_lock_findings(tomllib.loads(path.read_text())))
            continue
        try:
            lines = path.read_text().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        toml_section = ""
        for line_number, line in enumerate(lines, 1):
            if line.startswith("["):
                toml_section = line.strip()
            if match := _forbidden_surface_match(line, toml_section):
                findings.append(
                    f"{path.relative_to(REPO_ROOT)}:{line_number}: {match.group(0)}"
                )

    assert findings == [], "legacy object-store surface remains:\n" + "\n".join(
        findings
    )


def test_uv_cutoff_exemption_does_not_hide_forbidden_values() -> None:
    section = "[tool.uv.exclude-newer-package]"

    assert _forbidden_surface_match('boto3 = "2026-08-30T15:53:00Z"', section) is None
    match = _forbidden_surface_match('note = "boto3"', section)
    assert match is not None
    assert match.group(0) == "boto3"


def test_the_aws_sdk_is_forbidden_in_the_lock_and_every_project_file() -> None:
    """No AWS lane is left (2026-10-05), so no file may pin or import the SDK."""
    for line in ('    "boto3==1.43.78",', 'name = "botocore"', "import boto3"):
        match = _forbidden_surface_match(line, "")
        assert match is not None and match.group(0) in {"boto3", "botocore"}
    match = _forbidden_surface_match('s3_endpoint_url = "http://example"', "")
    assert match is not None and match.group(0) == "s3_endpoint_url"


def test_the_retired_ec2_lane_leaves_no_setting_or_module_name() -> None:
    """Retired 2026-10-05: its settings, env names and modules are forbidden."""
    for line in (
        "GE_EC2__ROLE_ARN=arn:aws:iam::123456789012:role/ge-ec2-worker",
        "from ge_core.config import Ec2Settings",
        "from ge_core.adapters import ec2_lane",
        "from ge_core import aws_federation",
    ):
        assert _forbidden_surface_match(line, "") is not None, line


def test_no_script_drives_the_retired_aws_estate() -> None:
    """Review finding: the AWS estate is gone, so no `scripts/aws*` tool is left."""
    assert sorted(path.name for path in (REPO_ROOT / "scripts").glob("aws*")) == []


def _lock(name: str, source: dict[str, str], *deps: str) -> dict[str, Any]:
    """One uv.lock package entry in the shape uv writes."""
    return {
        "name": name,
        "version": "1.0.0",
        "source": source,
        "dependencies": [{"name": dep} for dep in deps],
    }


def test_the_lock_refuses_the_aws_sdk_only_when_our_own_package_asks_for_it() -> None:
    """A third party needing boto3 is allowed; one of our packages naming it is not."""
    third_party = _lock("litellm", {"registry": "https://pypi.org/simple"}, "boto3")
    ours = _lock("ge-worker", {"editable": "services/worker"}, "litellm", "httpx")
    assert _first_party_lock_findings({"package": [third_party, ours]}) == []

    root = _lock("general-environments", {"virtual": "."}, "botocore")
    dev = _lock("ge-api", {"editable": "services/api"})
    dev["dev-dependencies"] = {"dev": [{"name": "boto3"}]}
    extra = _lock("ge-core", {"editable": "packages/ge-core"})
    extra["optional-dependencies"] = {
        "aws": [{"name": "s3transfer"}, {"name": "boto3"}]
    }
    assert _first_party_lock_findings({"package": [root, dev, extra]}) == [
        "uv.lock: general-environments -> botocore",
        "uv.lock: ge-api -> boto3",
        "uv.lock: ge-core -> boto3",
    ]
