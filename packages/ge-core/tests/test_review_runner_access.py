"""The review runner VM's account is granted only what `review_runners.tf` gives it."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/**/*.tf", "!infra/**/.terraform/**")
REVIEW_RUNNERS_TF = ROOT / "infra/control-plane/dev/review_runners.tf"
#: Every way the Terraform names the account.
_ACCOUNT = re.compile(
    r"local\.review_runner_member|google_service_account\.review_runner\b"
    r"|ge-review-runner"
)
#: The roles a pull request's code could use only if the container reached the token.
ROLES = {
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/artifactregistry.reader",
    "roles/iam.serviceAccountUser",
}


def test_no_other_terraform_file_names_the_runner_account() -> None:
    """A grant added elsewhere gives the VM that runs PR-authored code more access."""
    named = sorted(
        path.relative_to(ROOT).as_posix()
        for path in scanned_files(ROOT, SCANS, untracked=True)
        if _ACCOUNT.search(path.read_text())
    )

    assert named == [
        "infra/control-plane/dev/outputs.tf",
        "infra/control-plane/dev/review_runners.tf",
    ]


def test_the_runner_file_grants_only_the_vm_roles() -> None:
    """Report to Batch, write logs, read the image; the worker may act as it."""
    text = REVIEW_RUNNERS_TF.read_text()

    assert set(re.findall(r'"(roles/[^"]+)"', text)) == ROLES
    assert "secret" not in text.replace("holds no secret", "").lower()
