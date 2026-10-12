"""The plugin job's account holds no secret role: its one secret is granted per run."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
#: Every way the Terraform names the job's account.
_ACCOUNT = re.compile(
    r"local\.plugin_run_member|google_service_account\.plugin_run\b|ge-dev-plugin-run"
)


def _blocks(paths: list[Path]) -> list[tuple[str, str]]:
    """Every resource block in *paths* as (kind, text), matched by brace depth."""
    found = []
    for path in paths:
        text = path.read_text()
        for start in re.finditer(r'resource "([^"]+)" "[^"]+" \{', text):
            depth, index = 1, start.end()
            while depth and index < len(text):
                depth += {"{": 1, "}": -1}.get(text[index], 0)
                index += 1
            found.append((start.group(1), text[start.start() : index]))
    return found


def _secret_grants(paths: list[Path]) -> list[str]:
    """The blocks giving the job's account a Secret Manager role or a secret binding."""
    return [
        text
        for kind, text in _blocks(paths)
        if _ACCOUNT.search(text)
        and (kind.startswith("google_secret_manager") or "roles/secretmanager" in text)
    ]


def test_no_terraform_grants_the_plugin_jobs_account_a_secret() -> None:
    """CI review (PR 827): the worker grants each run's secret; Terraform never does."""
    terraform = sorted(
        path
        for path in (ROOT / "infra").rglob("*.tf")
        if ".terraform" not in path.parts
    )
    assert any(_ACCOUNT.search(path.read_text()) for path in terraform)

    assert _secret_grants(terraform) == []


def test_a_secret_grant_to_the_account_is_caught(tmp_path: Path) -> None:
    """The scan itself: a project secret role or a per-secret binding is found."""
    planted = tmp_path / "planted.tf"
    planted.write_text(
        'resource "google_project_iam_member" "a" {\n'
        '  role   = "roles/secretmanager.secretAccessor"\n'
        "  member = local.plugin_run_member\n}\n"
        'resource "google_secret_manager_secret_iam_member" "b" {\n'
        '  member = "serviceAccount:${google_service_account.plugin_run.email}"\n}\n'
    )

    assert len(_secret_grants([planted])) == 2
