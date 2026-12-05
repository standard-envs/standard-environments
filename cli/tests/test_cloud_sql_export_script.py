"""Exercise the operator export with a fake gcloud and no cloud credentials."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "infra/db-dumps/cloud-sql-export.sh"
ARGS = [
    "source-project",
    "backup-project",
    "backup-bucket",
    "export@example.com",
    "reader@example.com",
]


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
    if [[ $3 == wait ]]; then
      if [[ $FAKE_CASE == second-wait-failure && $4 == operation-ge-litellm-poc-pg ]]
      then exit 1; fi
    elif [[ $3 == describe ]]; then
      if [[ $FAKE_CASE == operation-error ]]; then printf 'DONE\\tERROR\\n'
      else printf 'DONE\\t\\n'; fi
    else exit 2; fi ;;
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

    def run(args=ARGS, case=""):
        """Return the real process result and fake CLI call ledger."""
        log.unlink(missing_ok=True)
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "FAKE_CALLS": str(log),
            "FAKE_CASE": case,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True
        )
        return result, [
            line.rstrip("\t").split("\t") for line in log.read_text().splitlines()
        ] if log.exists() else []

    return run


@pytest.mark.parametrize(
    "args",
    [
        ARGS[:-1],
        [ARGS[0], ARGS[0], *ARGS[2:]],
        [*ARGS[:2], "bucket/child", *ARGS[3:]],
        [*ARGS[:4], ARGS[3]],
        ["123456789", *ARGS[1:]],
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
    """A bucket name alone does not establish that the project owns it."""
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


def test_exports_both_databases_to_unique_verified_objects(export):
    """Only the SQL export identity writes while the backup reader checks metadata."""
    result, calls = export()
    assert result.returncode == 0, result.stderr
    assert calls[0] == [
        "projects",
        "describe",
        "backup-project",
        "--account=reader@example.com",
        "--project=backup-project",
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
    exports = [call for call in calls if call[:3] == ["sql", "export", "sql"]]
    assert len(exports) == 2
    for call, instance, database in zip(
        exports, ["ge-dev-pg", "ge-litellm-poc-pg"], ["ge", "litellm"], strict=True
    ):
        assert call[3] == instance
        assert call[4].startswith(f"gs://backup-bucket/{instance}/{database}/")
        assert call[4].endswith(".sql.gz")
        assert call[5:] == [
            f"--database={database}",
            "--project=source-project",
            "--account=export@example.com",
            "--async",
            "--quiet",
            "--format=value(name)",
        ]
        operation = f"operation-{instance}"
        assert [
            "sql",
            "operations",
            "wait",
            operation,
            "--timeout=unlimited",
            "--project=source-project",
            "--account=export@example.com",
        ] in calls
        assert [
            "sql",
            "operations",
            "describe",
            operation,
            "--project=source-project",
            "--account=export@example.com",
            "--format=value(status,error.errors)",
        ] in calls
        assert [
            "storage",
            "objects",
            "describe",
            call[4],
            "--project=backup-project",
            "--account=reader@example.com",
            "--raw",
            "--format=value(generation,size,crc32c)",
        ] in calls
    assert len(calls) == 10
    assert result.stdout.count("generation=100 bytes=50 crc32c=AAAAAA==") == 2
    assert "export@example.com" not in result.stdout
    assert "reader@example.com" not in result.stdout
    again, again_calls = export()
    assert again.returncode == 0
    assert {call[4] for call in exports}.isdisjoint(
        call[4] for call in again_calls if call[:3] == ["sql", "export", "sql"]
    )


@pytest.mark.parametrize(
    "case",
    [
        "export-failure",
        "operation-error",
        "missing-checksum",
        "empty-object",
        "missing-generation",
        "second-wait-failure",
    ],
)
def test_failure_never_reports_an_unverified_export(export, case):
    """A denied operation, missing metadata, or failed second export fails the run."""
    result, calls = export(case=case)
    assert result.returncode != 0
    exports = [call for call in calls if call[:3] == ["sql", "export", "sql"]]
    assert len(exports) == (2 if case == "second-wait-failure" else 1)
    assert result.stdout.count("generation=") == (
        1 if case == "second-wait-failure" else 0
    )
    assert "All exports verified" not in result.stdout
    assert not any("delete" in call or "rm" in call for call in calls)
