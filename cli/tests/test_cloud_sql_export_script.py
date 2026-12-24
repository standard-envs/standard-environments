"""Exercise the operator export with a fake gcloud and no cloud credentials."""

import os
import re
import subprocess
from pathlib import Path

import pytest

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra/db-dumps/cloud-sql-export.sh"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/cloud-sql-backups/*.tf",)
ARGS = [
    "source-project",
    "backup-project",
    "backup-bucket",
    "export@example.com",
    "reader@example.com",
]
RUN_ID = "20261205T110000Z-" + "a" * 32
DATABASES = {
    "ge-dev-pg": "ge",
    "ge-litellm-poc-pg": "litellm",
    "ge-refinement-pg": "refinement",
}
OPERATIONS = [f"operation-{instance}" for instance in DATABASES]
VERIFY_ARGS = ["verify", *ARGS, RUN_ID, *OPERATIONS]
OP_FORMAT = "json(name,status,error,operationType,targetId,targetProject,exportContext)"


@pytest.fixture
def export(tmp_path):
    """Run the script against a fake CLI that records every argument."""
    fake = tmp_path / "gcloud"
    log = tmp_path / "calls.tsv"
    fake.write_text(
        """#!/bin/bash
printf '%s\\t' "$@" >> "$FAKE_CALLS"
printf '\\n' >> "$FAKE_CALLS"
case "$1 $2" in
  'projects describe')
    if [[ $FAKE_CASE != missing-project-number ]]; then printf '123456789\\n'; fi ;;
  'storage buckets')
    case "$FAKE_CASE" in
      wrong-project) printf '987654321\\tenforced\\tTrue\\n' ;;
      missing-owner) printf '\\tenforced\\tTrue\\n' ;;
      public-bucket) printf '123456789\\tinherited\\tTrue\\n' ;;
      nonuniform-bucket) printf '123456789\\tenforced\\tFalse\\n' ;;
      *) printf '123456789\\tenforced\\tTrue\\n' ;;
    esac ;;
  'sql export')
    if [[ $FAKE_CASE == export-failure && $4 == ge-dev-pg ]]; then exit 1; fi
    printf 'operation-%s\\n' "$4" ;;
  'sql operations')
    [[ $3 == describe ]] || exit 2
    instance=${4#operation-}
    database=ge
    if [[ $instance == ge-litellm-poc-pg ]]; then database=litellm; fi
    if [[ $instance == ge-refinement-pg ]]; then database=refinement; fi
    status=DONE
    errors='{}'
    uri="gs://backup-bucket/$instance/$database/$FAKE_RUN_ID.sql.gz"
    case "$FAKE_CASE" in
      pending) status=RUNNING ;;
      operation-error) errors='{"errors":[{"code":"FAILED"}]}' ;;
      second-operation-error)
        if [[ $database == litellm ]]; then
          errors='{"errors":[{"code":"FAILED"}]}'
        fi ;;
      third-operation-error)
        if [[ $database == refinement ]]; then
          errors='{"errors":[{"code":"FAILED"}]}'
        fi ;;
      wrong-uri) uri="gs://backup-bucket/wrong.sql.gz" ;;
      wrong-instance) instance="other-instance" ;;
      wrong-database) database="other-database" ;;
      malformed-operation) printf 'invalid json\\n'; exit 0 ;;
    esac
    printf '{"name":"%s","status":"%s","error":%s,' "$4" "$status" "$errors"
    printf '"operationType":"EXPORT",'
    printf '"targetId":"%s","targetProject":"source-project",' "$instance"
    printf '"exportContext":{'
    printf '"uri":"%s","databases":["%s"],"fileType":"SQL"}}\\n' "$uri" "$database" ;;
  'storage objects')
    case "$FAKE_CASE" in
      missing-checksum) printf '100\\t50\\t\\n' ;;
      empty-object) printf '100\\t0\\tAAAAAA==\\n' ;;
      missing-generation) printf '\\t50\\tAAAAAA==\\n' ;;
      *) printf '100\\t50\\tAAAAAA==\\n' ;;
    esac ;;
  *) exit 2 ;;
esac
"""
    )
    fake.chmod(0o700)

    def run(args=None, case=""):
        """Return the real process result and fake CLI call ledger."""
        args = ["submit", *ARGS] if args is None else args
        log.unlink(missing_ok=True)
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "FAKE_CALLS": str(log),
            "FAKE_CASE": case,
            "FAKE_RUN_ID": args[6] if len(args) == 10 and args[0] == "verify" else "",
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
        )
        return result, [
            line.rstrip("\t").split("\t") for line in log.read_text().splitlines()
        ] if log.exists() else []

    return run


@pytest.mark.parametrize(
    "args",
    [
        ["submit", *ARGS[:-1]],
        ["submit", ARGS[0], ARGS[0], *ARGS[2:]],
        ["submit", *ARGS[:2], "bucket/child", *ARGS[3:]],
        ["submit", *ARGS[:4], ARGS[3]],
        ["submit", *ARGS[:4], "Export@EXAMPLE.com"],
        ["verify", *ARGS[:4], "Export@EXAMPLE.com", RUN_ID, *OPERATIONS],
        ["submit", "123456789", *ARGS[1:]],
        ["verify", *ARGS, "not-a-run-id", *OPERATIONS],
        ["verify", *ARGS, RUN_ID, *OPERATIONS[:2]],
        ["verify", *ARGS, RUN_ID, OPERATIONS[0], OPERATIONS[0], OPERATIONS[2]],
        ["verify", *ARGS, RUN_ID, OPERATIONS[0], OPERATIONS[1], OPERATIONS[0]],
        ["verify", *ARGS, RUN_ID, OPERATIONS[0], OPERATIONS[1], OPERATIONS[1]],
        ["verify", *ARGS, RUN_ID, "--bad-flag", *OPERATIONS[1:]],
        ["verify", *ARGS, RUN_ID, *OPERATIONS[:2], "--bad-flag"],
    ],
)
def test_refuses_invalid_or_same_project_arguments_before_cloud_calls(export, args):
    """No default, same-project destination, or ambiguous account is accepted."""
    result, calls = export(args)
    assert result.returncode != 0
    assert not calls


@pytest.mark.parametrize(
    "case", ["wrong-project", "missing-owner", "public-bucket", "nonuniform-bucket"]
)
def test_refuses_unverified_bucket_ownership_before_export(export, case):
    """A bucket name alone does not establish private, independent ownership."""
    result, calls = export(case=case)
    assert result.returncode != 0
    assert [call[:2] for call in calls] == [
        ["projects", "describe"],
        ["storage", "buckets"],
    ]


def test_refuses_missing_project_number_before_bucket_lookup(export):
    """The chosen destination project itself must be identified."""
    result, calls = export(case="missing-project-number")
    assert result.returncode != 0
    assert len(calls) == 1
    assert calls[0][:2] == ["projects", "describe"]


def test_submit_exports_every_database_without_waiting(export):
    """Submit three unique objects and print IDs; no polling or success claim."""
    result, calls = export()
    assert result.returncode == 0, result.stderr
    assert calls[0] == [
        "projects",
        "describe",
        "backup-project",
        "--project=backup-project",
        "--account=reader@example.com",
        "--format=value(projectNumber)",
    ]
    assert calls[1] == [
        "storage",
        "buckets",
        "describe",
        "gs://backup-bucket",
        "--project=backup-project",
        "--account=reader@example.com",
        "--raw",
        "--format=value(projectNumber,iamConfiguration.publicAccessPrevention,"
        "iamConfiguration.uniformBucketLevelAccess.enabled)",
    ]
    exports = calls[2:]
    assert len(exports) == 3
    run_id = next(
        line.split("=", 1)[1]
        for line in result.stdout.splitlines()
        if line.startswith("run_id=")
    )
    for call, (instance, database) in zip(exports, DATABASES.items(), strict=True):
        uri = f"gs://backup-bucket/{instance}/{database}/{run_id}.sql.gz"
        assert call == [
            "sql",
            "export",
            "sql",
            instance,
            uri,
            f"--database={database}",
            "--project=source-project",
            "--account=export@example.com",
            "--async",
            "--quiet",
            "--format=value(name)",
        ]
        assert f"operation=operation-{instance}" in result.stdout
    assert "All exports verified" not in result.stdout
    assert "generation=" not in result.stdout
    assert "export@example.com" not in result.stdout
    assert "reader@example.com" not in result.stdout
    again, again_calls = export()
    assert again.returncode == 0
    assert {call[4] for call in exports}.isdisjoint(call[4] for call in again_calls[2:])


def test_verify_checks_each_operation_once_then_the_exact_object(export):
    """Verify the submitted export and metadata without waiting or new exports."""
    result, calls = export(VERIFY_ARGS)
    assert result.returncode == 0, result.stderr
    expected = []
    for operation, (instance, database) in zip(
        OPERATIONS, DATABASES.items(), strict=True
    ):
        expected.extend(
            [
                [
                    "sql",
                    "operations",
                    "describe",
                    operation,
                    "--project=source-project",
                    "--account=export@example.com",
                    f"--format={OP_FORMAT}",
                ],
                [
                    "storage",
                    "objects",
                    "describe",
                    f"gs://backup-bucket/{instance}/{database}/{RUN_ID}.sql.gz",
                    "--project=backup-project",
                    "--account=reader@example.com",
                    "--raw",
                    "--format=value(generation,size,crc32c)",
                ],
            ]
        )
    assert calls[2:] == expected
    assert result.stdout.count("generation=100 bytes=50 crc32c=AAAAAA==") == 3
    assert "All exports verified" in result.stdout


def test_submit_failure_does_not_retry_or_claim_success(export):
    """A refused first export stops submission without a retry."""
    result, calls = export(case="export-failure")
    assert result.returncode != 0
    assert len(calls) == 3
    assert calls[-1][:4] == ["sql", "export", "sql", "ge-dev-pg"]
    assert "All exports verified" not in result.stdout


@pytest.mark.parametrize(
    "case",
    [
        "pending",
        "operation-error",
        "wrong-uri",
        "wrong-instance",
        "wrong-database",
        "malformed-operation",
        "missing-checksum",
        "empty-object",
        "missing-generation",
        "second-operation-error",
        "third-operation-error",
    ],
)
def test_verify_failure_never_reports_an_unverified_export(export, case):
    """Pending/wrong/failed operations and incomplete metadata never pass."""
    result, calls = export(VERIFY_ARGS, case=case)
    assert result.returncode != 0
    descriptions = [
        call for call in calls if call[:3] == ["sql", "operations", "describe"]
    ]
    verified = {"second-operation-error": 1, "third-operation-error": 2}.get(case, 0)
    assert len(descriptions) == verified + 1
    assert result.stdout.count("generation=") == verified
    assert "All exports verified" not in result.stdout
    assert not any(
        "wait" in call or "export" in call or "delete" in call for call in calls
    )
    if case in {
        "pending",
        "operation-error",
        "wrong-uri",
        "wrong-instance",
        "wrong-database",
        "malformed-operation",
    }:
        assert len(calls) == 3


def test_backup_root_does_not_grant_source_project_iam():
    """The proposal adds backup-bucket IAM, not new database export authority."""
    sources = "\n".join(
        path.read_text() for path in scanned_files(ROOT, SCANS, untracked=True)
    )
    project_iam = set(
        re.findall(r'resource "google_project_iam_([^"]+)" "([^"]+)"', sources)
    )
    assert project_iam == {
        ("custom_role", "reader_project"),
        ("member", "reader_project"),
    }
    assert "cloudsql.instances.export" not in sources
