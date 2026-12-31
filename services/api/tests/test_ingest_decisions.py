"""Unit checks for ingest classification and reporting decisions."""

import pytest

from ge_api.services.ingest import TaskOutcome


def test_trusted_manifest_digest_is_not_reported_as_checked():
    """A copied manifest digest is not independent verification."""
    digest = "sha256:" + "a" * 64
    outcome = TaskOutcome(
        name="example/task",
        manifest_digest=digest,
        computed_digest=digest,
        status="already_indexed",
        digest_trusted=True,
    )
    assert outcome.digest_checked is False
    assert outcome.digest_matches is False


def test_digest_report_excludes_trusted_and_incomplete_comparisons():
    """The match rate uses independently computed digests only."""
    from ge_api.services.ingest import DatasetIngestReport

    a, b = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name="example/verified",
                manifest_digest=a,
                computed_digest=a,
                status="verified",
            ),
            TaskOutcome(
                name="example/mismatch",
                manifest_digest=a,
                computed_digest=b,
                status="digest_mismatch",
            ),
            TaskOutcome(
                name="example/trusted",
                manifest_digest=a,
                computed_digest=a,
                status="already_indexed",
                digest_trusted=True,
            ),
            TaskOutcome(name="example/missing", manifest_digest=a, status="missing"),
        ],
    )
    assert report.digest_checked == 2
    assert report.digest_matched == 1
    assert report.digest_match_rate == 0.5
    assert [item.name for item in report.mismatches] == ["example/mismatch"]


def test_digest_report_without_comparisons_has_no_rate():
    """A run without comparable digests does not claim a zero match rate."""
    from ge_api.services.ingest import DatasetIngestReport

    report = DatasetIngestReport(dataset_name="example/data")
    assert report.digest_match_rate is None


def test_dataset_report_counts_drift_and_failures_separately():
    """Drifted imports count as ingested while missing or failed tasks do not."""
    from ge_api.services.ingest import DatasetIngestReport

    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(name="example/a", status="ingested"),
            TaskOutcome(name="example/b", status="ingested_drifted"),
            TaskOutcome(name="example/c", status="already_indexed"),
            TaskOutcome(name="example/d", status="verified"),
            TaskOutcome(name="example/e", status="missing"),
            TaskOutcome(name="example/f", status="identity_conflict"),
            TaskOutcome(name="example/g", status="failed"),
        ],
    )
    assert report.ingested == 2
    assert report.ingested_drifted == 1
    assert report.already_indexed == 1
    assert report.verified_only == 1
    assert report.failed == 3


def test_job_report_distinguishes_unreadable_from_incomplete_trials():
    """Damaged results are counted separately from trials still in progress."""
    from ge_api.services.ingest import JobIngestReport, TrialOutcome

    report = JobIngestReport(
        outcomes=[
            TrialOutcome(trial_name="a", status="ingested", task_resolved=True),
            TrialOutcome(trial_name="b", status="already_indexed", task_resolved=True),
            TrialOutcome(trial_name="c", status="incomplete"),
            TrialOutcome(trial_name="d", status="unreadable"),
            TrialOutcome(trial_name="e", status="failed"),
            TrialOutcome(trial_name="f", status="unreadable"),
        ]
    )
    assert report.ingested == 1
    assert report.already_indexed == 1
    assert report.incomplete == 1
    assert report.unreadable == 2
    assert report.failed == 1
    assert report.tasks_resolved == 2


def test_naive_harbor_timestamp_is_interpreted_in_utc():
    """A naive Harbor timestamp is retained with a UTC timezone."""
    from datetime import UTC, datetime

    from ge_api.services.ingest import _as_datetime

    assert _as_datetime("2026-08-17T19:54:35") == datetime(
        2026, 8, 17, 19, 54, 35, tzinfo=UTC
    )


def test_harbor_timestamp_keeps_its_explicit_offset():
    """An explicitly zoned Harbor timestamp keeps its instant."""
    from datetime import datetime, timedelta, timezone

    from ge_api.services.ingest import _as_datetime

    assert _as_datetime("2026-08-17T19:54:35+02:00") == datetime(
        2026, 8, 17, 19, 54, 35, tzinfo=timezone(timedelta(hours=2))
    )


def test_unparseable_harbor_timestamp_is_absent():
    """An invalid Harbor timestamp does not become a fabricated instant."""
    from ge_api.services.ingest import _as_datetime

    assert _as_datetime("not-a-date") is None


@pytest.mark.parametrize(
    ("existing", "expected_status", "expected_detail"),
    [
        ({"result.json"}, "unreadable", "result.json present but unparseable"),
        ({"verifier/reward.json"}, "incomplete", "graded but no result.json yet"),
        (set(), "incomplete", "no result.json (trial did not finish)"),
    ],
)
async def test_missing_payload_distinguishes_damaged_from_pending(
    monkeypatch, existing, expected_status, expected_detail
):
    """Existing result or reward files distinguish damaged and unfinished trials."""
    from pathlib import Path
    from unittest.mock import AsyncMock

    from ge_api.services.ingest import _classify_trial

    def is_file(path):
        """Answer from the listed Harbor filenames without reading the filesystem."""
        return str(path.relative_to("/trial")) in existing

    monkeypatch.setattr(Path, "is_file", is_file)
    result = await _classify_trial(AsyncMock(), Path("/trial"), None)
    assert result.status == expected_status
    assert result.detail == expected_detail


async def test_trial_without_usable_id_is_a_failed_import():
    """An unusable trial identifier cannot become an indexed trial."""
    from pathlib import Path
    from unittest.mock import AsyncMock

    from ge_api.services.ingest import _classify_trial

    result = await _classify_trial(AsyncMock(), Path("/trial"), {"id": "not-a-uuid"})
    assert result.status == "failed"
    assert result.detail == "result.json has no usable trial id"


async def test_new_trial_reports_resolved_task_and_reward_count():
    """A known digest reports its task and the team's reward dimensions, no seat's."""
    from pathlib import Path
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.dialects import postgresql

    from ge_api.services.ingest import _classify_trial

    trial_id = uuid4()
    session = AsyncMock()
    session.scalar.return_value = uuid4()
    session.get.return_value = None
    payload = {
        "id": str(trial_id),
        "_lock_task_digest": "sha256:" + "a" * 64,
        "verifier_result": {
            "rewards": {
                "accuracy": 1.0,
                "cost": 0.2,
                "seat_scores_v1": 1,
                "seat_scores/lead": 0.5,
            }
        },
    }
    result = await _classify_trial(session, Path("/trial"), payload)
    assert result.trial_id == trial_id
    assert result.status == "ingested"
    assert result.task_resolved is True
    assert result.reward_count == 2
    statement = session.scalar.await_args.args[0]
    compiled = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert f"tasks.digest = '{payload['_lock_task_digest']}'" in compiled


async def test_existing_trial_is_reported_as_already_indexed():
    """An existing trial is not counted as newly ingested on a rerun."""
    from pathlib import Path
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.ingest import _classify_trial

    session = AsyncMock()
    session.get.return_value = object()
    result = await _classify_trial(session, Path("/trial"), {"id": str(uuid4())})
    assert result.status == "already_indexed"


def test_three_digest_mismatches_stop_the_import():
    """Repeated disagreement stops an import before unresolvable rows are indexed."""
    from ge_api.services.ingest import (
        DatasetIngestReport,
        DigestMismatchError,
        _abort_on_systematic_mismatch,
    )

    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name=f"example/task-{i}",
                status="digest_mismatch",
                manifest_digest="sha256:" + "a" * 64,
                computed_digest="sha256:" + "b" * 64,
            )
            for i in range(3)
        ],
    )
    with pytest.raises(DigestMismatchError, match="3 of 3 digests disagree"):
        _abort_on_systematic_mismatch(report)


async def test_systematic_mismatch_rolls_back_current_batch_before_commit(monkeypatch):
    """A previously committed batch stays committed but the failing batch rolls back;
    each batch locks its own families' member rows."""
    from pathlib import Path
    from typing import Any
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import canonical_task_counts, ingest

    manifest_digest = "sha256:" + "a" * 64
    other_digest = "sha256:" + "b" * 64
    entries = [
        ingest.ManifestEntry(f"example/task-{i}", manifest_digest) for i in range(6)
    ]
    outcomes = [
        TaskOutcome(
            name=entry.qualified_name,
            manifest_digest=manifest_digest,
            computed_digest=manifest_digest if i < 3 else other_digest,
            status="verified" if i < 3 else "digest_mismatch",
        )
        for i, entry in enumerate(entries)
    ]
    monkeypatch.setattr(
        ingest,
        "read_dataset_manifest",
        Mock(return_value=({"name": "example/data", "version": "1.0.0"}, entries)),
    )
    monkeypatch.setattr(ingest, "detect_harbor_version", Mock(return_value=None))
    monkeypatch.setattr(ingest, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(ingest, "lock_orgs", AsyncMock())
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    ingest_one = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(ingest, "_ingest_one_task", ingest_one)
    session = AsyncMock()
    storage: Any = object()
    principal: Any = object()
    with pytest.raises(ingest.DigestMismatchError, match="3 of 6 digests disagree"):
        await ingest.ingest_dataset(
            session,
            storage,
            principal,
            Path("/dataset"),
            commit_every=3,
            record_images=False,
            verify_all=True,
        )
    assert ingest_one.await_count == 6
    assert [c.kwargs["families"] for c in lock_writes.await_args_list] == [
        [("example", f"task-{i}") for i in batch] for batch in (range(3), range(3, 6))
    ]
    session.commit.assert_awaited_once_with()
    session.rollback.assert_awaited_once_with()


async def test_a_batch_locks_no_member_rows_for_versions_it_will_not_write(monkeypatch):
    """A version indexed under a digest the import trusts returns before any write, so
    its family's member rows stay unlocked; a rehashed one may drift and locks."""
    from pathlib import Path
    from typing import Any
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import canonical_task_counts, ingest

    digests = [f"sha256:{i}" * 8 for i in range(4)]
    entries = [
        ingest.ManifestEntry(f"example/task-{i}", d) for i, d in enumerate(digests)
    ]
    monkeypatch.setattr(
        ingest,
        "read_dataset_manifest",
        Mock(return_value=({"name": "example/data", "version": "1.0.0"}, entries)),
    )
    monkeypatch.setattr(ingest, "detect_harbor_version", Mock(return_value=None))
    monkeypatch.setattr(
        ingest, "select_digest_sample", Mock(return_value=frozenset({2}))
    )
    monkeypatch.setattr(ingest, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(ingest, "lock_orgs", AsyncMock())
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    monkeypatch.setattr(
        ingest,
        "_ingest_one_task",
        AsyncMock(
            side_effect=[
                TaskOutcome(name=e.qualified_name, status="verified") for e in entries
            ]
        ),
    )
    session = AsyncMock()
    # The indexed digests, then every version of the identities the batch may write,
    # which a new version supersedes or a rehash refreshes (`identity_versions`).
    versions = [object(), object()]
    session.scalars.side_effect = [[digests[1], digests[2]], versions]
    storage: Any = object()
    principal: Any = object()
    await ingest.ingest_dataset(
        session,
        storage,
        principal,
        Path("/dataset"),
        commit_every=0,
        record_images=False,
    )
    written = [("example", "task-0"), ("example", "task-2"), ("example", "task-3")]
    lock_writes.assert_awaited_once_with(session, tasks=versions, families=written)
    (statement,) = session.scalars.await_args.args
    assert str(statement) == str(ingest.identity_versions(written))


def test_one_mismatch_in_ten_checked_digests_stops_the_import():
    """A systematic mismatch rate stops the import even below the count trigger."""
    from ge_api.services.ingest import (
        DatasetIngestReport,
        DigestMismatchError,
        _abort_on_systematic_mismatch,
    )

    a, b = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name="example/bad",
                status="digest_mismatch",
                manifest_digest=a,
                computed_digest=b,
            ),
            *[
                TaskOutcome(
                    name=f"example/good-{i}",
                    status="verified",
                    manifest_digest=a,
                    computed_digest=a,
                )
                for i in range(9)
            ],
        ],
    )
    with pytest.raises(DigestMismatchError, match="1 of 10 digests disagree"):
        _abort_on_systematic_mismatch(report)


def test_two_mismatches_in_a_small_sample_do_not_trigger_systematic_abort():
    """A small sample below the count trigger remains an ordinary mismatch."""
    from ge_api.services.ingest import (
        DatasetIngestReport,
        _abort_on_systematic_mismatch,
    )

    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name=f"example/task-{i}",
                status="digest_mismatch",
                manifest_digest="sha256:" + "a" * 64,
                computed_digest="sha256:" + "b" * 64,
            )
            for i in range(2)
        ],
    )
    _abort_on_systematic_mismatch(report)
    assert len(report.mismatches) == 2


def test_one_mismatch_in_eleven_checked_digests_does_not_abort():
    """A sample above the minimum remains below the mismatch rate trigger."""
    from ge_api.services.ingest import (
        DatasetIngestReport,
        _abort_on_systematic_mismatch,
    )

    a, b = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name="example/bad",
                status="digest_mismatch",
                manifest_digest=a,
                computed_digest=b,
            ),
            *[
                TaskOutcome(
                    name=f"example/good-{i}",
                    status="verified",
                    manifest_digest=a,
                    computed_digest=a,
                )
                for i in range(10)
            ],
        ],
    )
    _abort_on_systematic_mismatch(report)
    assert len(report.mismatches) == 1


def test_repaired_task_ids_exclude_tasks_without_repairs():
    """Only indexed tasks whose images were checked request return revalidation."""
    from uuid import uuid4

    from ge_api.services.ingest import DatasetIngestReport

    task_id = uuid4()
    report = DatasetIngestReport(
        dataset_name="example/data",
        outcomes=[
            TaskOutcome(
                name="example/repaired",
                status="already_indexed",
                repaired_task_id=task_id,
            ),
            TaskOutcome(name="example/verified", status="verified"),
        ],
    )
    assert report.repaired_task_ids == [task_id]


def test_unportable_images_exclude_published_registry_digests():
    """A report identifies only images recipients cannot pull from a registry."""
    from ge_api.services.images import ImageDigestSource, ResolvedImage
    from ge_api.services.ingest import DatasetIngestReport

    registry = ResolvedImage(
        reference="registry.example/image:v1",
        repository="registry.example/image",
        tag="v1",
        registry_host="registry.example",
        resolved_digest="sha256:" + "a" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
    )
    local = ResolvedImage(
        reference="local/image:v1",
        repository="local/image",
        tag="v1",
        registry_host=None,
    )
    report = DatasetIngestReport(
        dataset_name="example/data",
        images={registry.reference: registry, local.reference: local},
    )
    assert report.unportable_images == [local]


@pytest.mark.parametrize("value", [None, 123])
def test_nontext_harbor_timestamp_is_absent(value):
    """Missing or non-text Harbor timestamps cannot become instants."""
    from ge_api.services.ingest import _as_datetime

    assert _as_datetime(value) is None
