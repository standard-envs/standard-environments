from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

FORBIDDEN = re.compile(
    r"\bS3ObjectStorage\b"
    r"|\b(?:MinIO|minio)\b"
    r"|\bGE_API_S3_[A-Z0-9_]*\b"
    r"|\bs3_(?:endpoint_url|access_key|secret_key|region)\b"
    r"|\b(?:bundle_bucket|artifact_bucket)\b"
    r"|\b(?:boto3|botocore)\b"
)


def _owned_surfaces() -> list[Path]:
    roots = [
        REPO_ROOT / "packages",
        REPO_ROOT / "services",
        REPO_ROOT / "cli" / "src",
        REPO_ROOT / "cli" / "tests",
    ]
    files: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(REPO_ROOT)
            if "src" in relative.parts or "tests" in relative.parts:
                files.add(path)

    files.update(REPO_ROOT.glob("pyproject.toml"))
    files.update(REPO_ROOT.glob("uv.lock"))
    files.update(REPO_ROOT.glob("packages/*/pyproject.toml"))
    files.update(REPO_ROOT.glob("services/*/pyproject.toml"))
    files.update(REPO_ROOT.glob("cli/pyproject.toml"))
    for pattern in (
        "compose*.yml",
        "compose*.yaml",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        "Dockerfile*",
        ".env*",
        "Makefile",
    ):
        files.update(
            path
            for path in REPO_ROOT.rglob(pattern)
            if not {".git", "docs", ".notes"}.intersection(
                path.relative_to(REPO_ROOT).parts
            )
        )
    files.discard(Path(__file__).resolve())
    return sorted(files)


def test_s3_minio_and_boto_surfaces_are_fully_removed() -> None:
    findings: list[str] = []
    scanned = _owned_surfaces()
    assert scanned
    assert all(
        not {".git", "docs", ".notes"}.intersection(path.relative_to(REPO_ROOT).parts)
        for path in scanned
    )

    for path in scanned:
        try:
            lines = path.read_text().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for line_number, line in enumerate(lines, 1):
            if match := FORBIDDEN.search(line):
                findings.append(
                    f"{path.relative_to(REPO_ROOT)}:{line_number}: {match.group(0)}"
                )

    assert findings == [], "legacy object-store surface remains:\n" + "\n".join(
        findings
    )
