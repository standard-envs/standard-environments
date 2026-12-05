"""The default-branch read stores the snapshot; an explicit ref stores nothing."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import RepoSource
from ge_api.services import repo_sources
from ge_api.services.repo_imports import _set_roots
from ge_api.services.repo_sources import (
    SNAPSHOT_MAX_BYTES,
    SNAPSHOT_REASON_LIMIT,
    Headline,
    ManifestReport,
    headline_of,
)


def _source() -> SimpleNamespace:
    """A connected source with an empty snapshot and an event-marked stale time."""
    return SimpleNamespace(
        source_id=uuid4(),
        default_branch="main",
        manifest_path="se.toml",
        snapshot=None,
        snapshot_stale_at=datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
    )


#: A commit as `GithubApp.head_commit` returns it, the shape production stores.
COMMIT = "a" * 40


def _reports() -> list[ManifestReport]:
    """One found eval set at a commit."""
    return [ManifestReport("found", COMMIT, path="evals/one/se.toml")]


def _session(rowcount: int = 1) -> SimpleNamespace:
    """A session whose conditional update reports *rowcount* without a database."""
    return SimpleNamespace(
        flush=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(rowcount=rowcount)),
    )


class _RaceSession:
    """A session whose update lands only while the row still matches what was read."""

    def __init__(self, stale_at: datetime | None, snapshot=None) -> None:  # noqa: ANN001
        """Start with *stale_at* and *snapshot* as the row's persisted values."""
        self.persisted_stale_at = stale_at
        self.persisted_snapshot = snapshot
        self.flush = AsyncMock()
        self.executed = 0

    async def execute(self, statement) -> SimpleNamespace:  # noqa: ANN001
        """Compare the update's seen values with the row's, as the database would."""
        self.executed += 1
        params = statement.compile().params
        where = str(statement.whereclause)
        seen_stale = (
            None
            if "repo_sources.snapshot_stale_at IS NOT DISTINCT FROM NULL" in where
            else params["snapshot_stale_at_1"]
        )
        seen_snapshot = (
            None
            if "repo_sources.snapshot IS NOT DISTINCT FROM NULL" in where
            else params["snapshot_1"]
        )
        if (
            seen_stale != self.persisted_stale_at
            or seen_snapshot != self.persisted_snapshot
        ):
            return SimpleNamespace(rowcount=0)
        self.persisted_stale_at = None
        self.persisted_snapshot = params["snapshot"]
        return SimpleNamespace(rowcount=1)


@pytest.mark.anyio
async def test_default_branch_read_stores_the_snapshot(monkeypatch) -> None:
    """The default branch's sets land on the row and the event marker clears."""
    source, session = _source(), _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot == {
        "status": "found",
        "commit": COMMIT,
        "reason": None,
        "sets": [
            {
                "path": "evals/one/se.toml",
                "status": "found",
                "reason": None,
            }
        ],
    }
    assert source.snapshot_stale_at is None
    session.execute.assert_awaited()
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_explicit_ref_read_stores_nothing(monkeypatch) -> None:
    """A historical read leaves the default-branch snapshot and marker alone."""
    source, session = _source(), _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(session, source, object(), ref="release")

    assert source.snapshot is None
    assert source.snapshot_stale_at == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    session.flush.assert_not_awaited()


@pytest.mark.anyio
async def test_a_superseded_read_keeps_the_newer_snapshot(monkeypatch) -> None:
    """A conditional write that lost the marker race publishes nothing."""
    source = _source()
    newer = datetime(2026, 12, 4, 12, 5, tzinfo=UTC)
    newer_snapshot = {
        "status": "found",
        "commit": "newer",
        "reason": None,
        "sets": [],
    }
    source.snapshot = newer_snapshot
    session = _RaceSession(source.snapshot_stale_at, source.snapshot)

    async def read(*_args, **_kwargs):
        """Mark the row stale, as a webhook committing mid-read would."""
        source.snapshot_stale_at = newer
        session.persisted_stale_at = newer
        return _reports()

    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", read)

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is newer_snapshot
    assert source.snapshot_stale_at == newer
    assert session.executed == 1
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_an_unavailable_source_stores_its_status_and_reason(monkeypatch) -> None:
    """A revoked source clears its snapshot to the refusal the page must show."""
    source, session = _source(), _session()
    monkeypatch.setattr(
        repo_sources,
        "authorize_source",
        AsyncMock(
            side_effect=repo_sources.SourceUnavailable("disconnected", "App removed")
        ),
    )

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot == {
        "status": "disconnected",
        "commit": None,
        "reason": "App removed",
        "sets": [],
    }
    assert source.snapshot_stale_at is None


@pytest.mark.anyio
async def test_a_read_from_clean_state_cannot_overwrite_a_newer_snapshot(
    monkeypatch,
) -> None:
    """A worker that stores B while clean-state read A runs makes A ineligible."""
    source = _source()
    source.snapshot_stale_at = None
    session = _RaceSession(None, source.snapshot)
    newer_snapshot = {
        "status": "found",
        "commit": "newer",
        "reason": None,
        "sets": [],
    }

    async def read(*_args, **_kwargs):
        """Store B and clear the marker, as the webhook worker would."""
        session.persisted_snapshot = newer_snapshot
        return _reports()

    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", read)

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is None
    assert session.persisted_snapshot is newer_snapshot
    assert session.executed == 1


def test_a_huge_invalid_reason_is_bounded_in_the_snapshot() -> None:
    """A validation reason can exceed the manifest many times over; do not store it."""
    report = ManifestReport(
        "invalid", COMMIT, reason="x" * (SNAPSHOT_REASON_LIMIT + 500), path="a/se.toml"
    )

    payload = repo_sources.snapshot_of([report])

    assert len(payload["reason"]) == SNAPSHOT_REASON_LIMIT
    assert payload["reason"].endswith("…")
    assert len(payload["sets"][0]["reason"]) == SNAPSHOT_REASON_LIMIT


def _oversized_reports() -> list[ManifestReport]:
    """Enough capped reasons to serialize past the stored snapshot budget."""
    count = SNAPSHOT_MAX_BYTES // SNAPSHOT_REASON_LIMIT + 10
    return [
        ManifestReport(
            "invalid",
            COMMIT,
            reason="x" * SNAPSHOT_REASON_LIMIT,
            path=f"set-{index}/se.toml",
        )
        for index in range(count)
    ]


@pytest.mark.anyio
async def test_an_invalid_reason_is_bounded_while_reading(monkeypatch) -> None:
    """A huge validation reason must not stay in memory before the snapshot bound."""

    class Github:
        """A reader that returns an unparsable manifest."""

        async def read_file(self, *_args):  # noqa: ANN002, ANN202
            """The manifest bytes; parsing is replaced below."""
            return b"bad"

    def invalid(_raw):  # noqa: ANN001, ANN202
        """Raise the huge joined validation reason Pydantic can produce."""
        raise repo_sources.ManifestInvalid("x" * (SNAPSHOT_REASON_LIMIT + 500))

    monkeypatch.setattr(repo_sources, "parse_manifest", invalid)
    source = SimpleNamespace(full_name="acme/widgets")

    report = await repo_sources._read_set(  # noqa: SLF001
        source, Github(), "t", COMMIT, "se.toml", None
    )

    assert len(report.reason) == SNAPSHOT_REASON_LIMIT


@pytest.mark.anyio
async def test_a_metadata_read_keeps_no_manifest(monkeypatch) -> None:
    """A snapshot refresh needs each set's status, not its parsed command strings."""

    class Github:
        """A reader whose bytes parse to the sentinel below."""

        async def read_file(self, *_args):  # noqa: ANN002, ANN202
            """The manifest bytes; parsing is replaced below."""
            return b"x"

    monkeypatch.setattr(
        repo_sources,
        "parse_manifest",
        lambda _raw: SimpleNamespace(
            generate=SimpleNamespace(output="packages/plugins/code-review/evals")
        ),
    )
    source = SimpleNamespace(full_name="acme/widgets")

    report = await repo_sources._read_set(  # noqa: SLF001
        source, Github(), "t", COMMIT, "se.toml", None, keep_manifest=False
    )

    assert report.status == "found"
    assert report.manifest is None
    assert report.tasks_root() == "packages/plugins/code-review/evals"


@pytest.mark.anyio
async def test_an_oversized_clean_read_marks_the_source_stale(monkeypatch) -> None:
    """An oversized read found the stored snapshot wrong; leave it marked stale."""
    source = _source()
    source.snapshot_stale_at = None
    session = _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(
        repo_sources, "eval_sets", AsyncMock(return_value=_oversized_reports())
    )

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is None
    assert source.snapshot_stale_at is not None
    session.execute.assert_awaited_once()


@pytest.mark.anyio
async def test_a_read_of_a_changed_manifest_path_does_not_clear_the_marker(
    monkeypatch,
) -> None:
    """A re-add that moved manifest_path leaves the old path's snapshot unconfirmed."""
    source = _source()
    source.snapshot_stale_at = None
    source.snapshot = None

    class Session:
        """Require the update to compare the manifest path it read."""

        async def execute(self, statement):  # noqa: ANN001, ANN202
            """The path predicate is present; the fake row no longer matches it."""
            assert statement.compile().params["manifest_path_1"] == "se.toml"
            return SimpleNamespace(rowcount=0)

        flush = AsyncMock()

    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(Session(), source, object())

    assert source.snapshot_stale_at is None


class _Gate:
    """A fake semaphore that records whether it was entered."""

    def __init__(self) -> None:
        """Nothing entered yet."""
        self.entered = 0

    async def __aenter__(self):  # noqa: ANN204
        """Record the entry."""
        self.entered += 1

    async def __aexit__(self, *_args):  # noqa: ANN002, ANN204
        """Record nothing else."""


@pytest.mark.anyio
async def test_eval_sets_reads_under_the_shared_github_limit(monkeypatch) -> None:
    """Snapshot reads take the import worker's GitHub concurrency slot."""
    source, session = _source(), _session()
    gate = _Gate()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(session, source, object(), reads=gate)  # type: ignore[arg-type]

    assert gate.entered == 1


def test_an_oversized_snapshot_is_not_built() -> None:
    """The aggregate budget applies after every reason and set is added."""
    assert repo_sources.snapshot_of(_oversized_reports()) is None


@pytest.mark.anyio
async def test_a_read_with_an_oversized_snapshot_stores_nothing(monkeypatch) -> None:
    """An oversized payload stays out of the row and leaves the marker for later."""
    source, session = _source(), _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(
        repo_sources, "eval_sets", AsyncMock(return_value=_oversized_reports())
    )

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is None
    assert source.snapshot_stale_at == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    session.execute.assert_not_awaited()
    session.flush.assert_not_awaited()


def test_legacy_set_roots_use_the_metadata_tasks_root() -> None:
    """A metadata-only refresh still knows each set's [generate] output folder."""
    report = ManifestReport(
        "found",
        COMMIT,
        path="packages/plugins/code-review/se.toml",
        tasks_root_path="packages/plugins/code-review/evals",
    )

    assert _set_roots([report]) == {
        "packages/plugins/code-review/se.toml": "packages/plugins/code-review/evals"
    }


def test_an_absent_snapshot_is_sql_null_not_json_null() -> None:
    """`read_sets` compares SQL NULL; a JSON null would never match it."""
    assert RepoSource.__table__.c.snapshot.type.none_as_null is True


def test_a_source_listing_does_not_select_the_snapshot_blob() -> None:
    """The unpaginated list omits the deferred JSONB until a refresh asks for it."""
    sql = str(sa.select(RepoSource).compile(dialect=postgresql.dialect()))

    assert "repo_sources.snapshot," not in sql


def test_one_rule_decides_the_headline_and_the_reason() -> None:
    """One set keeps its reason; several keep the first found set's or the first's."""
    missing = ManifestReport("missing", COMMIT, reason="no se.toml", path="a/se.toml")
    found = ManifestReport("found", COMMIT, path="b/se.toml")
    invalid = ManifestReport("invalid", COMMIT, reason="bad toml", path="c/se.toml")

    assert headline_of([missing]) == Headline(missing, "no se.toml")
    assert headline_of([missing, found]) == Headline(found, None)
    assert headline_of([missing, invalid]) == Headline(missing, "no se.toml")
