"""Ticket 116 M3: the durable receipt every terminal import report leaves.

116-C5 asks for a terminal state that outlives the process that produced it.
`ImportReport` is a value returned to one caller: a curator who ran
`ge-ingest dataset`, saw `refused`, and closed the terminal has no way back to
what happened, and neither has anyone reconciling a catalog a week later.
`import_attempts` is that answer written down.

**The contract is a bijection, not a log level.** One row per terminal report
the publisher returns, no more and no fewer. A second row would make "how did
this import end" ambiguous; a missing one would make the terminal state
unreadable, which is the whole of the ticket. So the coverage test below
enumerates every terminal status the publisher can return rather than sampling
a few, and the companion tests pin the two edges: a failure that propagates is
not a terminal state, and cancellation is not one either.

**Where the row is written is the other half of the claim.** An accepted
publication and the row saying it was accepted share one transaction, so there
is no window in which the dataset exists and its receipt does not, and a
rollback takes both -- `commit_failure` below is what makes that observable. A
refusal reached before that transaction gets a short one of its own, because
the row *is* the terminal state rather than a note about it, and a refusal
whose receipt was never written is the one answer 116-C5 exists to prevent.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import sqlalchemy as sa

# The fixtures are re-exported in the redundant-alias form (`x as x`) so a
# test parameter of the same name does not read as a redefinition of the
# import it is meant to resolve against.
from harbor_dataset_test_support import (
    CREDENTIAL_CANARIES,
    BlockingVerifiedStorage,
    CanonicalFixture,
    CommittedPublication,
    PublisherFactory,
    TerminalCaseFactory,
    canonical_publication_count,
    import_attempt_rows,
    private_app_count,
    publisher_for_session,
    scan_publication_text_for,
    session_scope_for,
    valid_storage,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import (
    canonical_private_app_fixture as canonical_private_app_fixture,
)
from harbor_dataset_test_support import (
    canonical_private_app_import as canonical_private_app_import,
)
from harbor_dataset_test_support import (
    committed_private_publication as committed_private_publication,
)
from harbor_dataset_test_support import durable_database as durable_database
from harbor_dataset_test_support import publisher_factory as publisher_factory
from harbor_dataset_test_support import recording_storage as recording_storage
from harbor_dataset_test_support import (
    reviewed_private_fixture_catalog as reviewed_private_fixture_catalog,
)
from harbor_dataset_test_support import terminal_case as terminal_case
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import cli
from ge_api.db.tables.canonical_datasets import ImportAttempt
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import read_import_attempts

#: Exactly the keys a diagnostic may put in the JSONB column. Restated here
#: rather than read off the row, because the point is that the shape is closed:
#: a writer that widened it -- a path, a provider URL, a credential value --
#: would still produce a well-formed array and would fail only this.
DIAGNOSTIC_KEYS = {"code", "record_kind", "record_identity", "detail"}
TAXONOMY_REPORT = Path(__file__).parent / "data/taxonomy-classification.v1.json"


@pytest.mark.parametrize(
    "case,expected_status,expected_code",
    [
        ("accepted", "accepted", None),
        ("duplicate", "duplicate", None),
        ("identity_conflict", "refused", "identity_conflict"),
        ("task_conflict", "refused", "task_identity_conflict"),
        ("authoring_conflict", "refused", "task_identity_conflict"),
        ("unsupported_app", "unsupported", "unsupported_app_definition"),
        ("reviewed_conflict", "refused", "reviewed_component_conflict"),
        ("publication_conflict", "refused", "publication_conflict"),
    ],
)
async def test_every_terminal_report_writes_exactly_one_attempt(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
    case: str,
    expected_status: str,
    expected_code: str | None,
) -> None:
    """The durability contract, stated as a bijection.

    One row per returned report, on top of whatever the scenario's own setup
    already published. Every field is compared against the report rather than
    against a literal, because the row's job is to be readable *instead of*
    the report once the process is gone -- a column that drifted from what the
    caller was told would be worse than an absent one, since it reads as
    authoritative.

    `task_conflict` and `authoring_conflict` return the same code by two
    different routes and are both enumerated on purpose: the first refuses in
    the preflight, the second inside the publication transaction, so only the
    second exercises a receipt written after that transaction has rolled back.
    A publisher that recorded refusals in the caller's transaction would pass
    every case here except that one.
    """
    scenario = await terminal_case(case)

    report = await scenario.publisher.publish(scenario.validated)

    attempts = await import_attempt_rows(session, report.manifest_digest)
    assert report.status == expected_status
    assert len(attempts) == scenario.prior_attempts + 1
    attempt = attempts[-1]
    assert attempt.status == expected_status
    assert attempt.manifest_digest == report.manifest_digest
    assert attempt.format_version == report.format_version
    assert attempt.dataset_identity == report.dataset_identity
    assert attempt.task_total == report.task_total
    assert attempt.app_total == report.app_total
    assert attempt.private_app_total == report.private_app_total
    assert attempt.created_by == users["admin"]
    assert [item["code"] for item in attempt.diagnostics] == (
        [] if expected_code is None else [expected_code]
    )
    assert all(set(item) == DIAGNOSTIC_KEYS for item in attempt.diagnostics)
    assert (attempt.dataset_id is not None) is (
        expected_status in {"accepted", "duplicate"}
    )


@pytest.mark.parametrize(
    "case", ["storage_failure", "post_upload_db_failure", "commit_failure"]
)
async def test_a_propagating_failure_writes_no_attempt(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
    case: str,
) -> None:
    """No report, no row -- the same edge M2 drew for its own vocabulary.

    A failure that propagates is a retry, not an outcome. Recording it would
    put a row in an append-only log describing an import that never reached a
    terminal state, which is worse than a gap because it reads as one.

    `commit_failure` is the harder one: the publication transaction runs to
    completion and only then fails at its own edge, so every row it wrote --
    the receipt included -- has to go back. Both counts are checked, because
    the claim is that the two move together, and a publisher that had already
    committed the acceptance somewhere would leave one of them standing.
    Which transaction the receipt rode in is pinned from the other side by
    `test_an_accepted_receipt_rides_the_publication_transaction`; this test
    alone would also pass for a publisher that never got as far as writing it.
    """
    scenario = await terminal_case(case)
    published_before = await canonical_publication_count(session)

    with pytest.raises((OSError, sa.exc.SQLAlchemyError)):
        await scenario.publisher.publish(scenario.validated)

    assert await import_attempt_rows(session, scenario.manifest_digest) == ()
    assert await canonical_publication_count(session) == published_before


async def test_cancellation_writes_no_attempt(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
) -> None:
    """A cancelled import is not a terminal state and leaves no receipt.

    The publisher already refuses to convert cancellation into a status; this
    is the same claim one layer down. A row saying `refused` for an import
    somebody stopped would be a durable statement that the dataset was
    rejected, which is a different fact entirely.
    """
    storage = BlockingVerifiedStorage(block_on_call=2)
    publisher = publisher_factory(storage)
    operation = asyncio.create_task(publisher.publish(canonical_import))
    # Bounded rather than bare: a publisher that stopped before the gated
    # write should fail this test, not park the suite on it.
    await asyncio.wait_for(storage.blocked.wait(), timeout=30)

    operation.cancel()
    storage.release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert await import_attempt_rows(session, canonical_import.manifest_digest) == ()


async def test_a_refusal_is_durable_though_it_published_nothing(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
) -> None:
    """The counterpart to `commit_failure`: a receipt with no publication.

    Together the two pin the placement rather than merely the existence of a
    row. An accepted receipt cannot outlive a rolled-back publication, and a
    refusal's receipt has to survive the absence of one -- a refusal recorded
    only inside the transaction that refused it would be rolled back with it
    and leave exactly the silent terminal state 116-C5 is about.
    """
    scenario = await terminal_case("task_conflict")

    report = await scenario.publisher.publish(scenario.validated)

    attempts = await import_attempt_rows(session, scenario.manifest_digest)
    assert report.status == "refused"
    assert [item.status for item in attempts] == ["refused"]
    assert attempts[0].dataset_id is None
    assert await canonical_publication_count(session) == 0


async def test_an_accepted_receipt_rides_the_publication_transaction(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
) -> None:
    """The accepted row is written in the publication's transaction, not beside it.

    Asserted by budget rather than by inspection: the publisher is handed a
    scope that fails the *third* transaction it opens, and an acceptance is
    allowed two -- the preflight and the publication. So this passes only if
    the receipt was added to the second one. A publisher that recorded the
    acceptance in a short transaction of its own would open that third scope
    and fail here, having already committed a publication whose receipt then
    never lands: exactly the window -- dataset without receipt -- that putting
    the write inside the transaction exists to close.

    `commit_failure` in the propagating-failure suite is the other jaw of the
    same claim, at the other end: when the publication rolls back, the receipt
    goes with it. Neither test alone pins the placement; together they do.
    """
    scenario = await terminal_case("accepted_no_third")

    report = await scenario.publisher.publish(scenario.validated)

    attempts = await import_attempt_rows(session, scenario.manifest_digest)
    assert report.status == "accepted"
    assert [item.status for item in attempts] == ["accepted"]
    assert attempts[0].dataset_id is not None
    assert await canonical_publication_count(session) == 1


async def test_a_refusal_whose_receipt_cannot_be_written_is_not_returned(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
) -> None:
    """Fail closed: no receipt, no report.

    The alternative -- return the refusal anyway and let the write fail
    quietly -- hands a caller `refused` with nothing durable behind it, which
    is precisely the state 116-C5 exists to prevent and is indistinguishable
    from a correct one at the call site. Raising instead costs a retry, and
    the retry re-derives the same refusal from the same rows, because nothing
    about the refusal was consumed by attempting to record it.
    """
    scenario = await terminal_case("refusal_receipt_failure")

    with pytest.raises(sa.exc.SQLAlchemyError):
        await scenario.publisher.publish(scenario.validated)

    assert await import_attempt_rows(session, scenario.manifest_digest) == ()


async def test_exact_replay_appends_a_duplicate_beside_the_accepted_row(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """The log is a receipt, not a memoization cache.

    The replay's `duplicate` is re-derived from
    `canonical_dataset_publications` under the publication's own locks, and
    then appended -- it is not read back out of this table. That keeps one
    idempotency mechanism in the system instead of two, and it means the log
    answers "what happened, and when" rather than "what would happen".
    """
    publisher = publisher_for_session(session, users["admin"])

    first = await publisher.publish(canonical_private_app_import)
    replay = await publisher.publish(canonical_private_app_import)

    attempts = await import_attempt_rows(session, first.manifest_digest)
    assert [first.status, replay.status] == ["accepted", "duplicate"]
    assert [item.status for item in attempts] == ["accepted", "duplicate"]
    assert len({item.dataset_id for item in attempts}) == 1
    assert attempts[0].private_app_total == 1
    assert attempts[0].created_at <= attempts[1].created_at


async def test_a_duplicate_receipt_counts_the_private_apps_the_dataset_holds(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
) -> None:
    """A replay's receipt must not read 0 private apps for a dataset with one.

    The duplicate short-circuit answers before any app is classified, so the
    plan it hands back is empty and `len(plans)` would record a dataset
    carrying one private app as carrying none. That is wrong in the direction
    that matters: "no private apps" is an answer an auditor acts on, and a
    receipt is read precisely when nobody can re-run the import to check.

    The count is re-derived from `dataset_private_apps` under the same locks
    instead. Copying it out of the earlier `accepted` row was the alternative
    and was rejected -- the log would then be answering from itself rather
    than from the aggregate, which is the memoization-cache reading the table
    is explicitly not. Storing NULL was the other, and the column is NOT NULL
    by Task 1's schema, which is a decision this task does not get to reopen.
    """
    scenario = await terminal_case("duplicate")

    report = await scenario.publisher.publish(scenario.validated)

    attempts = await import_attempt_rows(session, scenario.manifest_digest)
    assert [item.status for item in attempts] == ["accepted", "duplicate"]
    assert await private_app_count(session) == 1
    assert [item.private_app_total for item in attempts] == [1, 1]
    assert [item.app_total for item in attempts] == [2, 2]
    assert report.private_app_total == 1


async def test_the_publication_sweep_reads_the_attempt_log_it_covers(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """The credential sweep's claim over `import_attempts`, made non-vacuous.

    `_SCANNED_PUBLICATION_TABLES` has listed this table since Task 4, but
    nothing wrote to it until now -- so every canary assertion that named it
    was answered by an empty table, which is the same answer a leak-free
    column gives. An accepted publication now leaves a row there, so searching
    for a value the row genuinely holds proves the sweep reaches it and that a
    real leak in `diagnostics` would have a name to report.
    """
    publisher = publisher_for_session(session, users["admin"])

    report = await publisher.publish(canonical_private_app_import)

    assert report.status == "accepted"
    assert "import_attempts.manifest_digest" in await scan_publication_text_for(
        session, (report.manifest_digest,)
    )
    assert "import_attempts.status" in await scan_publication_text_for(
        session, ("accepted",)
    )
    assert await scan_publication_text_for(session, CREDENTIAL_CANARIES) == []


async def test_import_report_survives_process_restart(
    committed_private_publication: CommittedPublication,
) -> None:
    """116-C5: the terminal state outlives the process that produced it.

    A second engine over the same database, built after the publisher's own
    engine is disposed -- not a second session on the same connection, which
    would prove only that the row is visible to the transaction that wrote
    it. What an operator has the morning after an import is a new process
    and a manifest digest, and this is that.
    """
    await committed_private_publication.dispose()

    async with committed_private_publication.reopen() as session:
        attempts = await read_import_attempts(
            session, committed_private_publication.manifest_digest
        )

    assert [item.status for item in attempts] == ["accepted"]
    assert attempts[0].private_app_total == 1
    assert attempts[0].dataset_id == committed_private_publication.dataset_id
    assert attempts[0].created_by == "dev-admin"


async def test_an_importer_stage_refusal_through_the_cli_leaves_a_receipt(
    session: AsyncSession,
    users: dict[str, str],
    canonical_fixture: CanonicalFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal that never reaches the publisher is still durable.

    `manifest_digest_mismatch` is decided by M1, which holds no session and
    must not acquire one -- it validates manifests for a dry run that is
    supposed to reach neither Postgres nor a bucket. So the write path's owner
    records it: the CLI already holds the session scope and the publisher, and
    it is the only place that knows this run was a write rather than a
    verification. Without this, the one refusal an operator is most likely to
    hit is the one refusal they cannot read back -- which is exactly the hole
    116-C5 names.

    The digest recorded is the one the manifest actually hashes to, not the
    one the operator expected. A row keyed on the expected digest would be a
    receipt for a manifest that does not exist.
    """
    monkeypatch.setattr(cli, "session_scope", session_scope_for(session))
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: valid_storage())
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(canonical_fixture.root),
            "--expected-digest",
            f"sha256:{'0' * 64}",
            "--taxonomy-report",
            str(TAXONOMY_REPORT),
            "--as-user",
            users["admin"],
        ]
    )

    result = await cli._run_dataset(args)

    assert result == 2
    attempts = await import_attempt_rows(session, canonical_fixture.manifest_digest)
    assert [item.status for item in attempts] == ["refused"]
    assert [item["code"] for item in attempts[0].diagnostics] == [
        "manifest_digest_mismatch"
    ]
    assert all(set(item) == DIAGNOSTIC_KEYS for item in attempts[0].diagnostics)
    assert attempts[0].diagnostics[0]["record_kind"] == "manifest"
    assert attempts[0].diagnostics[0]["record_identity"] == "manifest"
    assert attempts[0].dataset_id is None
    assert attempts[0].created_by == users["admin"]


async def test_a_refusal_decided_before_the_hash_files_no_receipt(
    session: AsyncSession,
    users: dict[str, str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the receipt contract: a refusal with no manifest.

    `path_forbidden` is decided by `open_root`, before a single byte has been
    hashed, so the report carries no manifest digest at all -- and the
    commonest operator mistake, a wrong path, is exactly this case. There is
    nothing to file a receipt *under*: `import_attempts.manifest_digest` is
    NOT NULL and CHECK-constrained to `sha256:<64 hex>`, which is the schema
    saying a receipt is a statement about a manifest. Recording one anyway
    turns a refusal the operator should read into an `IntegrityError` the CLI
    does not catch.

    So the assertion is a conjunction, not a choice: the operator still gets
    `refused` and the diagnostic on the way out, *and* the durable log stays
    empty. Counting every row in the table rather than the rows for one
    digest, because the digest under test is the empty string -- a query keyed
    on it would pass against a writer that filed the receipt under something
    else.
    """
    monkeypatch.setattr(cli, "session_scope", session_scope_for(session))
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: valid_storage())
    before = await session.scalar(sa.select(sa.func.count()).select_from(ImportAttempt))
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(tmp_path / "no-such-dataset"),
            "--expected-digest",
            f"sha256:{'0' * 64}",
            "--taxonomy-report",
            str(TAXONOMY_REPORT),
            "--as-user",
            users["admin"],
        ]
    )

    result = await cli._run_dataset(args)

    assert result == 2
    printed = capsys.readouterr().out.splitlines()
    assert printed[0].split()[0] == "refused"
    assert printed[1].split()[0] == "path_forbidden"
    after = await session.scalar(sa.select(sa.func.count()).select_from(ImportAttempt))
    assert (before, after) == (0, 0)
