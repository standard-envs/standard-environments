"""The `ge` repository's cleanup policy never matches an image infra pins by digest."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (
    "infra/**/*.tf",
    "infra/**/*.tfvars",
    "!infra/**/tests/**",
    "!infra/**/.terraform/**",
)


def _cleaned_packages() -> list[str]:
    """The packages the gcpbatch cleanup policy is scoped to, from its JSON source."""
    from ge_core.registry_cleanup import RUNNER_PACKAGES

    return list(RUNNER_PACKAGES)


def test_no_cleaned_package_is_pinned_by_digest_in_infra() -> None:
    """Review finding (U10): litellm's Cloud Run job pins catalog-sync by digest, so a
    package any Terraform pins by digest must stay out of the age-based delete."""
    packages = _cleaned_packages()
    assert packages
    pinned = sorted(
        f"{path.relative_to(ROOT)}: {package}"
        for path in scanned_files(ROOT, SCANS, untracked=True)
        for package in packages
        if _pins_a_cleaned_package(path.read_text(), [package])
    )
    assert pinned == []


def _pins_a_cleaned_package(text: str, packages: list[str]) -> bool:
    """A digest pin on any package the policy's prefixes match, as Terraform does."""
    return any(
        re.search(rf"/{re.escape(package)}[^@\s\"']*@sha256:", text)
        for package in packages
    )


def test_terraform_reads_the_cleaned_packages_from_the_shared_file() -> None:
    """Codex PR 616: Terraform and the publisher read one list, not two copies."""
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    assert re.search(
        r'registry_cleanup\s*=\s*jsondecode\(file\("\$\{path\.module\}/\.\./\.\./'
        r'packages/ge-core/src/ge_core/registry_cleanup\.json"\)\)',
        text,
    )
    assert "local.registry_cleanup.runner_packages" in text
    assert "repository_id = local.registry_cleanup.repository" in text


def test_the_pin_scan_matches_packages_the_way_the_policy_does() -> None:
    """Codex PR 616: the policy matches by prefix, so `batch-runner-env@sha256:` is
    as much at risk as `batch-runner@sha256:`; the scan must see both."""
    digest = "sha256:" + "a" * 64
    for package in ("batch-runner", "batch-runner-env", "batch-runner/x"):
        text = f'image = "us-east1-docker.pkg.dev/p/ge/{package}@{digest}"'
        assert _pins_a_cleaned_package(text, ["batch-runner"])
    assert not _pins_a_cleaned_package(
        f'image = "us-east1-docker.pkg.dev/p/ge/catalog-sync@{digest}"',
        ["batch-runner"],
    )
