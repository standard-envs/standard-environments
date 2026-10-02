from __future__ import annotations

import re
import subprocess
from fnmatch import fnmatch
from pathlib import Path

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


def _owned_surfaces() -> list[Path]:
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
        in_code_surface = relative.parts[:1] in (("packages",), ("services",)) or (
            relative.parts[:2] in (("cli", "src"), ("cli", "tests"))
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


def _aws_sdk_owner(path: Path) -> bool:
    relative = path.relative_to(REPO_ROOT).as_posix()
    return relative in {
        "packages/ge-core/pyproject.toml",
        "uv.lock",
        # The EC2 lane (2026-10-02): keyless role session, VM probe, launch and reap.
        "packages/ge-core/src/ge_core/aws_federation.py",
        "packages/ge-core/src/ge_core/ec2_session_probe.py",
        "packages/ge-core/src/ge_core/adapters/ec2_lane.py",
        "packages/ge-core/src/ge_core/harbor/ec2_environment.py",
    }


def test_legacy_object_store_removed_and_aws_sdk_confined_to_batch() -> None:
    findings: list[str] = []
    scanned = _owned_surfaces()
    assert scanned
    assert all(
        not UNOWNED_DIRS.intersection(path.relative_to(REPO_ROOT).parts)
        for path in scanned
    )

    for path in scanned:
        try:
            lines = path.read_text().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        toml_section = ""
        for line_number, line in enumerate(lines, 1):
            if line.startswith("["):
                toml_section = line.strip()
            checked = (
                re.sub(r"\b(?:boto3|botocore)\b", "aws_sdk", line)
                if _aws_sdk_owner(path)
                else line
            )
            if match := _forbidden_surface_match(checked, toml_section):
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


def test_aws_sdk_exception_does_not_restore_the_api_storage_backend() -> None:
    # The GCP runner bootstrap reads only `gs://` since the S3 CAS was retired.
    assert not _aws_sdk_owner(
        REPO_ROOT / "packages/ge-core/src/ge_core/runner_bootstrap.py"
    )
    assert not _aws_sdk_owner(REPO_ROOT / "services/api/src/ge_api/settings.py")
    assert not _aws_sdk_owner(REPO_ROOT / "packages/ge-core/src/ge_core/config.py")
    match = _forbidden_surface_match('s3_endpoint_url = "http://example"', "")
    assert match is not None and match.group(0) == "s3_endpoint_url"


def test_no_script_drives_the_retired_aws_estate() -> None:
    """Review finding: the AWS estate is gone, so no `scripts/aws*` tool is left."""
    assert sorted(path.name for path in (REPO_ROOT / "scripts").glob("aws*")) == []
