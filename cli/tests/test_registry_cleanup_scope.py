"""The `ge` repository's cleanup policy never matches an image infra pins by digest."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _cleaned_packages() -> list[str]:
    """Return the `runner_packages` the gcpbatch cleanup policy is scoped to."""
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    match = re.search(r"runner_packages\s*=\s*\[([^\]]*)\]", text)
    assert match is not None, "infra/gcpbatch/main.tf names no runner_packages"
    return re.findall(r'"([^"]+)"', match.group(1))


def test_no_cleaned_package_is_pinned_by_digest_in_infra() -> None:
    """Review finding (U10): litellm's Cloud Run job pins catalog-sync by digest, so a
    package any Terraform pins by digest must stay out of the age-based delete."""
    packages = _cleaned_packages()
    assert packages
    pinned = sorted(
        f"{path.relative_to(ROOT)}: {package}"
        for path in (ROOT / "infra").rglob("*")
        if path.suffix in {".tf", ".tfvars"}
        and "tests" not in path.parts
        and ".terraform" not in path.parts
        for package in packages
        if re.search(rf"/{re.escape(package)}@sha256:", path.read_text())
    )
    assert pinned == []


def test_the_cleaned_packages_are_the_ones_task_publishes_refuse() -> None:
    """Codex PR 616: Terraform's list and the publish guard's list are one fact."""
    from ge_api.services.dataset_images import RUNNER_PACKAGES

    assert _cleaned_packages() == list(RUNNER_PACKAGES)
