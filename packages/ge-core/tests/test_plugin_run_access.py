"""The plugin job's account holds no secret role beyond alert triage's named four."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/**/*.tf", "!infra/**/.terraform/**")
#: The one file allowed to bind the job's account to secrets, and its names' prefix.
ALERT_TRIAGE_TF = ROOT / "infra/control-plane/dev/alert_triage.tf"
ALERT_TRIAGE_PREFIX = "alert-triage-"
#: Every way the Terraform names the job's account.
_ACCOUNT = re.compile(
    r"local\.plugin_run_member|google_service_account\.plugin_run\b|ge-dev-plugin-run"
)


def _blocks(paths: list[Path]) -> list[tuple[Path, str, str]]:
    """Every resource block in *paths* as (path, kind, text), matched by brace depth."""
    found = []
    for path in paths:
        text = path.read_text()
        for start in re.finditer(r'resource "([^"]+)" "[^"]+" \{', text):
            depth, index = 1, start.end()
            while depth and index < len(text):
                depth += {"{": 1, "}": -1}.get(text[index], 0)
                index += 1
            found.append((path, start.group(1), text[start.start() : index]))
    return found


def _secret_grants(paths: list[Path]) -> list[tuple[Path, str, str]]:
    """The blocks giving the job's account a Secret Manager role or a secret binding."""
    return [
        block
        for block in _blocks(paths)
        if _ACCOUNT.search(block[2])
        and (
            block[1].startswith("google_secret_manager")
            or "roles/secretmanager" in block[2]
        )
    ]


def _unnamed_grants(paths: list[Path]) -> list[Path]:
    """The files binding the job's account to secrets, alert triage's grants aside."""
    return [
        path
        for path, kind, text in _secret_grants(paths)
        if path != ALERT_TRIAGE_TF
        or kind != "google_secret_manager_secret_iam_member"
        or "roles/secretmanager.secretAccessor" not in text
    ]


def _granted_names() -> list[str]:
    """The secret names in alert_triage.tf's default list, which its grants iterate."""
    block = re.search(r"default = \[(.*?)\]", ALERT_TRIAGE_TF.read_text(), re.S)
    assert block, "alert_triage.tf lists no secrets"
    return re.findall(r'"([^"]+)"', block.group(1))


def test_terraform_grants_the_job_only_alert_triages_secrets() -> None:
    """The worker grants each run's secret; only alert triage's four are Terraform's."""
    terraform = scanned_files(ROOT, SCANS, untracked=True)
    assert any(_ACCOUNT.search(path.read_text()) for path in terraform)

    assert _unnamed_grants(terraform) == []
    assert _secret_grants(terraform), "alert triage's grants are gone"


def test_every_secret_alert_triage_is_granted_carries_its_prefix() -> None:
    """A secret outside alert triage's names cannot ride in on its variable."""
    names = _granted_names()

    assert names
    assert all(name.startswith(ALERT_TRIAGE_PREFIX) for name in names)


def test_a_secret_grant_to_the_account_is_caught(tmp_path: Path) -> None:
    """The scan: a project secret role or a binding outside alert triage is found."""
    planted = tmp_path / "planted.tf"
    planted.write_text(
        'resource "google_project_iam_member" "a" {\n'
        '  role   = "roles/secretmanager.secretAccessor"\n'
        "  member = local.plugin_run_member\n}\n"
        'resource "google_secret_manager_secret_iam_member" "b" {\n'
        '  member = "serviceAccount:${google_service_account.plugin_run.email}"\n}\n'
    )

    assert len(_unnamed_grants([planted])) == 2


def test_alert_triages_own_file_may_not_widen_to_a_project_role(
    tmp_path: Path, monkeypatch
) -> None:
    """In alert_triage.tf only the per-secret accessor binding passes."""
    own = tmp_path / "alert_triage.tf"
    own.write_text(
        'resource "google_project_iam_member" "wide" {\n'
        '  role   = "roles/secretmanager.admin"\n'
        "  member = local.plugin_run_member\n}\n"
    )
    monkeypatch.setitem(globals(), "ALERT_TRIAGE_TF", own)

    assert _unnamed_grants([own]) == [own]
