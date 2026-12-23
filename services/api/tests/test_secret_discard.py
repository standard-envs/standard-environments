"""A secret no row names is handed to the cleanup pass, and one still in use stays."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

import ge_api.db.session  # noqa: F401 -- registers the commit hooks
from ge_api import cli
from ge_api.db import background
from ge_api.db.tables import UserCredential
from ge_api.routers import settings
from ge_api.services import credentials, gateway_cleanup
from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.gateway_cleanup import CleanupVersion
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from scripts.repo_scans import scanned_files

SERVICES = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/src/**/*.py", "services/worker/src/**/*.py")
OLD = CleanupVersion("secret", "file:old")
LIFECYCLE = SimpleNamespace(secret_ref=lambda route_id: f"file:key-{route_id}")


@pytest.fixture
def asks() -> Iterator[list[tuple[CleanupVersion, ...]]]:
    """What each ask that went out carried."""
    sent: list[tuple[CleanupVersion, ...]] = []

    async def starter(versions: Sequence[CleanupVersion] = ()) -> None:
        """Record the ask."""
        sent.append(tuple(versions))

    gateway_cleanup.set_gateway_cleanup_starter(starter)
    yield sent
    gateway_cleanup.set_gateway_cleanup_starter(None)


async def _settle() -> None:
    """Wait until no background ask or retry is left."""
    async with asyncio.timeout(1):
        while background._running:
            await background.drain_beside()
            await asyncio.sleep(0)


async def _refreshed(sync: Session) -> None:
    """Publish a refresh that replaces `file:old` inside *sync*'s transaction."""
    row = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="key",
        secret_ref="file:old",
    )
    session = SimpleNamespace(
        sync_session=sync,
        scalar=AsyncMock(return_value=row),
        execute=AsyncMock(),
        flush=AsyncMock(),
    )
    staged = credentials._StagedCredentialRefresh(
        row.credential_id,
        "owner",
        "file:old",
        SimpleNamespace(blob="new", expires_at=None),
    )
    store = SimpleNamespace(put=AsyncMock(return_value="file:new"))
    await credentials._publish_credential_refresh(session, store, staged)
    assert row.secret_ref == "file:new"


async def test_a_committed_refresh_hands_over_the_secret_it_replaced(asks) -> None:
    """One ask carries the old ref, and never the new one."""
    sync = Session()
    sync.begin()
    await _refreshed(sync)
    await _settle()
    assert asks == []

    sync.commit()
    await _settle()

    assert asks == [(OLD,)]


async def test_a_rolled_back_refresh_hands_over_nothing(asks) -> None:
    """The row still names the old secret, so a later commit must not carry it."""
    sync = Session()
    sync.begin()
    await _refreshed(sync)
    sync.rollback()
    sync.commit()
    await _settle()

    assert asks == []


async def test_a_probe_that_revokes_in_its_callers_transaction_hands_over_at_commit(
    monkeypatch, asks
) -> None:
    """The fallback when its own connection could not commit the revoke."""
    sync = Session()
    sync.begin()
    row = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="key",
        secret_ref="file:old",
    )
    session = SimpleNamespace(
        sync_session=sync, get=AsyncMock(return_value=row), flush=AsyncMock()
    )
    rejected = ProbeResult(ProbeVerdict.REJECTED, "401")
    monkeypatch.setattr(
        credentials, "probe_credential", AsyncMock(return_value=rejected)
    )
    monkeypatch.setattr(
        credentials, "_persist_revocation", AsyncMock(return_value=(False, None))
    )

    with pytest.raises(credentials.CredentialUnusable):
        await credentials.preflight_probe(
            session,
            AsyncMock(),
            user_id="owner",
            credential_ids=[row.credential_id],
            http=AsyncMock(),
        )
    sync.commit()
    await _settle()

    assert row.revoked_at is not None
    assert asks == [(OLD,)]


async def test_failed_asks_are_retried_with_the_secrets_each_carried(
    monkeypatch, asks
) -> None:
    """Two asks fail while the first one's retry waits; neither ref is lost."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0)
    record = gateway_cleanup._starter
    left = 2

    async def refused_twice(versions: Sequence[CleanupVersion] = ()) -> None:
        """Fail the first two asks."""
        nonlocal left
        if left:
            left -= 1
            raise ConnectionError("temporal is restarting")
        await record(versions)

    gateway_cleanup.set_gateway_cleanup_starter(refused_twice)
    gateway_cleanup.start_gateway_cleanup(["file:a"])
    gateway_cleanup.start_gateway_cleanup(["file:b"])
    await _settle()

    assert {version.row_id for ask in asks for version in ask} == {"file:a", "file:b"}


async def test_a_revoke_whose_delete_was_refused_hands_the_secret_over(
    monkeypatch, asks
) -> None:
    """The row is revoked already, so the request still answers."""
    row = UserCredential(secret_ref="file:old")
    monkeypatch.setattr(settings, "revoke_credential", AsyncMock(return_value=row))
    monkeypatch.setattr(settings, "_read", lambda credential: credential)
    store = SimpleNamespace(delete=AsyncMock(side_effect=OSError("vault down")))

    answer = await settings.delete_user_credential(
        SimpleNamespace(user_id="owner"),
        SimpleNamespace(commit=AsyncMock()),
        SimpleNamespace(secrets=store),
        uuid4(),
    )
    await _settle()

    assert answer is row
    assert asks == [(OLD,)]


async def test_a_delete_that_worked_asks_for_nothing(asks) -> None:
    """The secret is gone."""
    store = SimpleNamespace(delete=AsyncMock())

    await gateway_cleanup.destroy_secret(store, "file:old")
    await _settle()

    store.delete.assert_awaited_once_with("file:old")
    assert asks == []


class Database:
    """The columns the check reads, as `table.column` to (value, retired) rows, with
    each job's status; *race* changes them after the read numbered *after*."""

    def __init__(
        self,
        rows: dict[str, list[tuple[Any, bool]]] | None = None,
        jobs: dict[UUID, RunStatus] | None = None,
        race: Callable[[Database], None] | None = None,
        after: int = 0,
    ) -> None:
        """Hold these rows."""
        self.rows = dict(rows or {})
        self.jobs = dict(jobs or {})
        self.race, self.after, self.reads = race, after, 0

    async def execute(self, *_: object) -> None:
        """Take the registry lock."""

    async def scalars(self, statement: sa.Select[Any]) -> list[Any]:
        """Answer one column's read as Postgres would filter it."""
        (column,) = statement.selected_columns
        name = f"{column.table.name}.{column.key}"
        if name == "job_submissions.job_id":
            (listed,) = statement.compile().params.values()
            wanted = "NOT IN" not in str(statement)
            found = [
                job for job, status in self.jobs.items() if (status in listed) is wanted
            ]
        else:
            live_only = "IS NULL" in str(statement)
            rows = self.rows.get(name, [])
            found = [value for value, retired in rows if not (retired and live_only)]
        self.reads += 1
        if self.race is not None and self.reads == self.after:
            self.race(self)
        return found


async def test_only_a_secret_no_live_row_names_is_orphaned() -> None:
    """A released plugin route can be revived, so its ref counts; a revoked key's does
    not; and a migrated vault's copy counts by its hex."""
    database = Database(
        {
            "user_credentials.secret_ref": [("kms:live", False), ("file:gone", True)],
            "user_tailnets.secret_ref": [
                ("file:network", False),
                ("file:expired", True),
            ],
            "workflow_databases.secret_ref": [("file:database", False)],
            "plugin_run_gateway_routes.secret_ref": [("file:released", True)],
        }
    )
    refs = [
        "file:network",
        "file:database",
        "file:expired",
        "file:live",
        "file:gone",
        "file:released",
        "file:setting",
        "file:nobody",
    ]

    orphaned = await credentials.orphaned_secrets(
        database, refs, None, keep=["file:setting"]
    )

    assert orphaned == ["file:expired", "file:gone", "file:nobody"]


async def test_a_table_that_does_not_say_when_it_gives_a_secret_up_stops_the_check(
    monkeypatch,
) -> None:
    """Counted as never given up, a revoked key's secret would stay for good."""
    monkeypatch.delitem(credentials._SECRET_OWNER_RETIRED, "user_tailnets")

    with pytest.raises(KeyError, match="user_tailnets"):
        await credentials.orphaned_secrets(Database(), ["file:any"], None)


def test_only_a_plugin_routes_retired_marker_is_ever_cleared() -> None:
    """Any other row stays retired, so no row names again what it gave up."""
    cleared = re.compile(
        r"\b(?:revoked_at|released_at|purged_at)\b[^=:\n]*=[^=\n]*\bNone\b"
    )
    clearing = {
        path.name
        for path in scanned_files(SERVICES.parent, SCANS, untracked=True)
        if cleared.search(path.read_text())
    }

    # A relay slot and a blog reviewer own no secret.
    assert clearing == {"gateway_activation.py", "relay_slots.py", "blog_reviews.py"}


async def test_a_moved_plugin_routes_uncommitted_key_stays() -> None:
    """Its committed row still names the old gateway's ref."""
    route_id = uuid4()
    database = Database(
        {
            "plugin_run_gateway_routes.route_id": [(route_id, False)],
            "plugin_run_gateway_routes.secret_ref": [("file:old-gateway", False)],
        }
    )
    written = LIFECYCLE.secret_ref(route_id)

    assert await credentials.orphaned_secrets(database, [written], LIFECYCLE) == []


@pytest.mark.parametrize(
    ("status", "stays"),
    [
        (status, status in (RunStatus.PENDING, RunStatus.RUNNING))
        for status in RunStatus
    ],
)
async def test_a_launching_jobs_uncommitted_judge_key_stays(status, stays) -> None:
    """Its route row is not committed; a finished job's leftover key is an orphan."""
    job_id = uuid4()
    written = LIFECYCLE.secret_ref(role_route_id(job_id, JUDGE_ROLE))

    orphaned = await credentials.orphaned_secrets(
        Database(jobs={job_id: status}), [written], LIFECYCLE
    )

    assert orphaned == ([] if stays else [written])


@pytest.mark.parametrize("after", range(1, 12))
async def test_a_job_that_finishes_during_the_check_keeps_its_judge_key(after) -> None:
    """Its row commits before it finishes, so whichever of the 11 reads it falls
    after, the jobs read before the columns name one of them."""
    job_id = uuid4()
    written = LIFECYCLE.secret_ref(role_route_id(job_id, JUDGE_ROLE))

    def finish(database: Database) -> None:
        """Commit the launch's route row, then the job's end."""
        database.rows["plugin_run_gateway_routes.secret_ref"] = [(written, True)]
        database.jobs[job_id] = RunStatus.SUCCEEDED

    database = Database(jobs={job_id: RunStatus.RUNNING}, race=finish, after=after)

    assert await credentials.orphaned_secrets(database, [written], LIFECYCLE) == []
    assert database.reads == 11


class RefusingVault:
    """A vault of three secrets no row names, which refuses to delete *refused*."""

    def __init__(self, refused: str | None) -> None:
        """Hold the three secrets."""
        self.held, self.refused = ["file:a", "file:b", "file:c"], refused

    async def iter_refs(self) -> AsyncIterator[str]:
        """Each ref held when the listing began."""
        for ref in list(self.held):
            yield ref

    async def delete(self, ref: str) -> None:
        """Forget *ref*, unless it is the refused one."""
        if ref == self.refused:
            raise PermissionError("the vault said no")
        self.held.remove(ref)


@pytest.mark.parametrize(
    ("argv", "refused", "listed", "left", "code"),
    [
        ([], "file:a", ["file:b", "file:c"], ["file:a"], 1),
        ([], None, ["file:a", "file:b", "file:c"], [], 0),
        (["--dry-run"], "file:a", *[["file:a", "file:b", "file:c"]] * 2, 0),
    ],
)
async def test_gc_tries_every_secret_and_reports_a_refused_one(
    monkeypatch, capsys, argv, refused, listed, left, code
) -> None:
    """The first delete's refusal skips no other, is named, and fails the command."""
    vault = RefusingVault(refused)

    @asynccontextmanager
    async def scope() -> AsyncIterator[Database]:
        """A database that names no secret."""
        yield Database()

    monkeypatch.setattr(cli, "get_settings", Mock())
    monkeypatch.setattr(cli, "build_secret_store", Mock(return_value=vault))
    monkeypatch.setattr(
        cli, "build_services", Mock(return_value=Mock(gateway_route_lifecycle=None))
    )
    monkeypatch.setattr(cli, "settings_secret_refs", Mock(return_value=()))
    monkeypatch.setattr(cli, "session_scope", scope)
    args = cli.build_parser().parse_args(["credentials", "gc", *argv])

    assert await cli._run_credentials_gc(args) == code

    assert vault.held == left
    out, err = capsys.readouterr()
    assert re.findall(r"^  (file:\w)$", out, re.MULTILINE) == listed
    assert ("file:a" in err) is (code == 1)
