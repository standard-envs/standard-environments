"""454: a Batch VM's identity can never delete or overwrite a stored run tree."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/gcpbatch/*.tf",)
#: Outside named run and conversion outputs, neither role can delete or overwrite.
_NON_DELETING = {"roles/storage.objectViewer", "roles/storage.objectCreator"}
_RUNNER = "google_service_account.runner.email"


_SHARED_BUCKET_MEMBERS = {
    '"serviceAccount:${google_service_account.runner.email}"',
    '"serviceAccount:${google_service_account.worker.email}"',
}
_BUCKET_MEMBER_HEADER = re.compile(
    r'^[ \t]*resource[ \t]*"google_storage_bucket_iam_member"[ \t]*"[^"]+"[ \t]*\{'
)
_CANARY_BUCKET_HEADER = re.compile(
    r'^[ \t]*resource[ \t]*"google_storage_bucket_iam_member"'
    r'[ \t]*"canary_[^"]+"[ \t]*\{'
)


def _resource_blocks(text: str, kind: str) -> list[str]:
    """Every `resource "<kind>"` block in *text*, matched by brace depth."""
    found = []
    pattern = rf'^[ \t]*resource[ \t]*"{kind}"[ \t]*"[^"]+"[ \t]*\{{'
    for start in re.finditer(pattern, text, re.MULTILINE):
        depth, index = 1, start.end()
        while depth and index < len(text):
            depth += {"{": 1, "}": -1}.get(text[index], 0)
            index += 1
        found.append(text[start.start() : index])
    return found


def _blocks(kind: str) -> list[str]:
    """Every `resource "<kind>"` block, matched by brace depth, not by indentation."""
    return [
        block
        for path in scanned_files(ROOT, SCANS, untracked=True)
        for block in _resource_blocks(path.read_text(), kind)
    ]


def _is_allowed_bucket_iam_block(block: str) -> bool:
    """Accept only a runner/worker member grant or a canary CAS member grant."""
    if not _BUCKET_MEMBER_HEADER.match(block):
        return False
    members = re.findall(r"^\s*member\s*=\s*(.+?)\s*$", block, re.MULTILINE)
    if len(members) == 1 and members[0] in _SHARED_BUCKET_MEMBERS:
        return True
    buckets = re.findall(r"^\s*bucket\s*=\s*(.+?)\s*$", block, re.MULTILINE)
    return bool(
        _CANARY_BUCKET_HEADER.match(block)
        and buckets == ["data.google_storage_bucket.cas.name"]
    )


def _write_table() -> dict[str, str]:
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    rows = re.findall(r'\w+\s*=\s*\{ role = "([^"]+)", prefix = "([^"]+)" \}', text)
    return {prefix: role for role, prefix in rows}


def test_the_runner_reaches_the_batch_bucket_through_member_grants_only() -> None:
    # A binding or policy resource is authoritative and would bypass the rules below.
    for kind in (
        "google_storage_bucket_iam_binding",
        "google_storage_bucket_iam_policy",
    ):
        assert not [b for b in _blocks(kind) if "google_storage_bucket.batch" in b]
    project = [b for b in _blocks("google_project_iam_member") if _RUNNER in b]
    assert not [b for b in project if "roles/storage" in b]


def test_an_unconditional_runner_grant_on_the_batch_bucket_cannot_delete() -> None:
    grants = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block and _RUNNER in block
    ]
    unconditional = [grant for grant in grants if "condition {" not in grant]
    assert len(grants) > len(unconditional) > 0
    for grant in unconditional:
        assert re.search(r'role\s*=\s*"([^"]+)"', grant).group(1) in _NON_DELETING  # type: ignore[union-attr]


def test_every_conditional_runner_grant_is_bound_to_its_tables_prefix() -> None:
    conditional = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block
        and _RUNNER in block
        and "condition {" in block
    ]
    assert conditional
    for grant in conditional:
        # The expression is built from the row's own prefix, so the table is the truth.
        assert "for_each = local.runner_batch_writes" in grant
        assert "role     = each.value.role" in grant
        # The whole expression, so nothing can be OR-ed onto the prefix test.
        expression = re.search(r'expression = "(.*)"\n', grant)
        assert expression is not None
        assert expression.group(1) == (
            'resource.name.startsWith(\\"${local.batch_objects}/${each.value.prefix}\\")'
        )


def test_only_live_output_prefixes_carry_a_role_that_can_delete() -> None:
    """Replacement and deletion stay confined to the three named output prefixes."""
    table = _write_table()
    assert table["sha256/"] == "roles/storage.objectCreator"
    assert {p for p, role in table.items() if role not in _NON_DELETING} == {
        "jobs/",
        "skill2env/generation/",
        "skill2env/validation/",
    }


def test_canary_job_role_waits_for_the_iam_api() -> None:
    """A fresh project enables IAM before creating the canary's custom role."""
    header = 'resource "google_project_iam_custom_role" "canary_job_objects" {'
    [role] = [
        block
        for block in _blocks("google_project_iam_custom_role")
        if block.startswith(header)
    ]
    assert re.search(
        r"^\s*depends_on\s*=\s*\[google_project_service\.apis"
        r'\["iam\.googleapis\.com"\]\]\s*$',
        role,
        re.MULTILINE,
    )


def test_only_the_shared_accounts_and_the_canary_cas_pair_hold_bucket_grants() -> None:
    """Every bucket IAM block targets the shared runner/worker or a canary CAS grant."""
    blocks = [
        block
        for kind in (
            "google_storage_bucket_iam_member",
            "google_storage_bucket_iam_binding",
            "google_storage_bucket_iam_policy",
        )
        for block in _blocks(kind)
    ]
    assert blocks
    assert any(_CANARY_BUCKET_HEADER.match(block) for block in blocks)
    unexpected = [
        block.splitlines()[0]
        for block in blocks
        if not _is_allowed_bucket_iam_block(block)
    ]
    assert not unexpected, f"unexpected bucket IAM blocks: {unexpected}"


def test_bucket_grant_guard_extracts_valid_hcl_whitespace() -> None:
    """Disallowed bucket grants are caught with single or extra HCL header spaces."""
    body = (
        "\n"
        "  for_each = local.job_accounts\n"
        "  bucket   = google_storage_bucket.batch.name\n"
        '  role     = "roles/storage.objectViewer"\n'
        '  member   = "serviceAccount:${each.value.email}"\n'
        "}\n"
    )
    for header in (
        'resource "google_storage_bucket_iam_member" "extra" {',
        'resource  "google_storage_bucket_iam_member"  "extra"  {',
        'resource\t"google_storage_bucket_iam_member"\t"extra"{',
    ):
        blocks = _resource_blocks(header + body, "google_storage_bucket_iam_member")
        assert len(blocks) == 1, f"missed header: {header!r}"
        assert not _is_allowed_bucket_iam_block(blocks[0])


def test_skill2env_phase_outputs_allow_progress_replacement_without_control_writes():
    """Phase outputs can be replaced; trusted control records stay read-only."""
    from uuid import uuid4

    def object_name(job, phase, file):
        """Where the removed Skill2Env GCP runner wrote one phase file."""
        return f"skill2env/{phase}/{job}/{file}"

    table = _write_table()
    job = uuid4()
    for phase in ("generation", "validation"):
        name = object_name(job, phase, "progress/0.json")
        assert any(
            name.startswith(prefix) and role == "roles/storage.objectAdmin"
            for prefix, role in table.items()
        )
    control = object_name(job, "control", "request.json")
    assert not any(
        control.startswith(prefix) and role != "roles/storage.objectViewer"
        for prefix, role in table.items()
    )
