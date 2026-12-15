"""Owner deletion must never remove another owner's call record."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import Forbidden, NotFound

from ge_worker.batch_events import call_record_insert
from ge_worker.call_record_deletion import delete_owner_objects

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def empty_result(rowcount: int = 1) -> Mock:
    """A statement result with no returned rows, as for an already-removed record."""
    return Mock(rowcount=rowcount, mappings=lambda: Mock(all=lambda: []))


@pytest.mark.parametrize("kind", ["owner", "expiry", "legacy"])
@pytest.mark.parametrize("removed", [True, False], ids=["deleted", "raced-away"])
async def test_record_deletes_update_only_returned_run_contributions(
    monkeypatch: pytest.MonkeyPatch, kind: str, removed: bool
) -> None:
    """A delete updates summaries from RETURNING in its transaction, including races."""
    from unittest.mock import AsyncMock

    import sqlalchemy as sa

    from ge_api.db.tables.gateway_routes import GatewayCallRecord
    from ge_worker import call_record_deletion as records

    name = "users/owner/call"
    returned = (
        [
            {
                **dict.fromkeys(GatewayCallRecord.__table__.c.keys()),
                "object_name": name,
                "user_id": "owner",
                "call_id": "call",
                "status": "success",
                "key_kind": "se",
                "se_key_prefix": "se-prefix",
                "run_summary_id": "run-id",
            }
        ]
        if removed
        else []
    )
    steps = []
    statements = []

    async def execute(statement):
        """Return only the rows actually removed, independent of the earlier read."""
        statements.append(statement)
        if isinstance(statement, sa.sql.dml.Delete):
            steps.append("delete")
            return Mock(mappings=lambda: Mock(all=lambda: returned))
        return Mock(rowcount=1, all=lambda: [(name, "owner")])

    async def apply(session, before, after):
        """Record the delta before the deletion's transaction can commit."""
        steps.append("apply")

    changes = AsyncMock(side_effect=apply)
    monkeypatch.setattr(records, "apply_call_changes", changes, raising=False)
    session = Mock(
        execute=AsyncMock(side_effect=execute),
        commit=AsyncMock(side_effect=lambda: steps.append("commit")),
        rollback=AsyncMock(),
        scalars=AsyncMock(return_value=[name]),
        get=AsyncMock(
            return_value=Mock(
                pending=True,
                cutoff=NOW,
                account_deleted=False,
                generation=1,
                object_created_at=NOW - timedelta(days=1),
                user_id="owner",
            )
        ),
    )
    bucket = Mock()
    bucket.list_blobs.return_value = []

    if kind == "owner":
        await records.settle_deletion(session, "owner", bucket)
    elif kind == "expiry":
        await records.settle_expiry(session, name, bucket, NOW)
    else:
        await records.backfill_creation_times(session, bucket)

    deletion = next(s for s in statements if isinstance(s, sa.sql.dml.Delete))
    # Only the fields apply_call_changes reads come back, not the whole row.
    assert {column.name for column in deletion._returning} == {
        "user_id",
        "se_key_prefix",
        "run_summary_id",
        "session",
        "prompt_tokens",
        "completion_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "started_at",
        "ended_at",
    }
    changes.assert_awaited_once_with(session, returned, [])
    start = steps.index("delete")
    assert steps[start : start + 2] == ["delete", "apply"]


async def test_refused_expiry_changes_no_run_summary(monkeypatch) -> None:
    """A storage owner mismatch removes no row and sends no summary delta."""
    from unittest.mock import AsyncMock

    from ge_worker import call_record_deletion as records

    changes = AsyncMock()
    monkeypatch.setattr(records, "apply_call_changes", changes, raising=False)
    session = Mock(
        get=AsyncMock(
            return_value=Mock(
                user_id="owner", object_created_at=NOW - timedelta(days=1)
            )
        ),
        commit=AsyncMock(),
        execute=AsyncMock(),
    )
    replaced = blob("other", NOW - timedelta(days=1))
    replaced.name = "users/owner/call"
    bucket = Mock(list_blobs=Mock(return_value=[replaced]))

    with pytest.raises(RuntimeError, match="changed"):
        await records.settle_expiry(session, replaced.name, bucket, NOW)

    session.execute.assert_not_awaited()
    changes.assert_not_awaited()


@pytest.fixture
def gateway_wakes() -> None:
    """These isolated unit tests never invoke a gateway wake."""


def blob(owner: str | None, created: datetime, generation: int = 7) -> Mock:
    """An object as returned by the storage list API."""
    result = Mock()
    result.name = "users/a_b/sessions/s/call.json.gz"
    result.metadata = {"user_id": owner} if owner is not None else {}
    result.time_created = created
    result.generation = generation
    return result


def test_only_exact_owner_before_cutoff_is_deleted() -> None:
    """Sanitized prefix collisions and new records must be preserved."""
    owned = blob("a/b", NOW - timedelta(seconds=1))
    other = blob("a?b", NOW - timedelta(seconds=1))
    newer = blob("a/b", NOW + timedelta(seconds=1))
    bucket = Mock()
    bucket.list_blobs.return_value = [owned, other, newer]

    assert list(delete_owner_objects(bucket, "a/b", NOW)) == [owned.name]
    bucket.list_blobs.assert_called_once_with(prefix="users/a_b/")
    owned.delete.assert_called_once_with(if_generation_match=7)
    other.delete.assert_not_called()
    newer.delete.assert_not_called()


def test_missing_owner_keeps_request_pending() -> None:
    """An unidentifiable object in a shared prefix cannot be called deleted."""
    unknown = blob(None, NOW - timedelta(seconds=1))
    bucket = Mock()
    bucket.list_blobs.return_value = [unknown]

    with pytest.raises(ValueError, match="owner"):
        list(delete_owner_objects(bucket, "a/b", NOW))
    unknown.delete.assert_not_called()


@pytest.mark.parametrize(
    ("attribute", "value", "problem"),
    [
        ("metadata", {}, "no owner metadata"),
        ("time_created", None, "no creation time"),
        ("generation", None, "no generation"),
    ],
    ids=["owner", "creation-time", "generation"],
)
def test_a_refused_object_fails_the_pass_after_the_owners_objects_go(
    attribute: str, value: object, problem: str
) -> None:
    """Each object the pass refuses keeps the request pending, but only after every
    object the owner is shown to own is deleted."""
    unknown = blob("a/b", NOW - timedelta(seconds=1))
    setattr(unknown, attribute, value)
    owned = blob("a/b", NOW - timedelta(seconds=1))
    bucket = Mock()
    bucket.list_blobs.return_value = [unknown, owned]
    removed: list[str] = []

    with pytest.raises(
        ValueError, match=f"1 object\\(s\\) refused, first: .* {problem}"
    ):
        for name in delete_owner_objects(bucket, "a/b", NOW):
            removed.append(name)
    assert removed == [owned.name]
    owned.delete.assert_called_once_with(if_generation_match=7)
    unknown.delete.assert_not_called()


def test_permission_failure_propagates_and_does_not_delete_next_object() -> None:
    """The durable request remains outstanding on a failed storage operation."""
    first = blob("a/b", NOW - timedelta(seconds=1))
    first.delete.side_effect = Forbidden("no access")
    second = blob("a/b", NOW - timedelta(seconds=1))
    bucket = Mock()
    bucket.list_blobs.return_value = [first, second]

    with pytest.raises(Forbidden):
        list(delete_owner_objects(bucket, "a/b", NOW))
    second.delete.assert_not_called()


def test_already_missing_object_is_idempotent() -> None:
    """A prior attempt may have deleted the object before its transaction committed."""
    missing = blob("a/b", NOW - timedelta(seconds=1))
    missing.delete.side_effect = NotFound("gone")
    bucket = Mock()
    bucket.list_blobs.return_value = [missing]

    assert list(delete_owner_objects(bucket, "a/b", NOW)) == [missing.name]


def test_owned_object_without_creation_time_keeps_request_pending() -> None:
    """A missing creation time cannot safely be compared with the request cutoff."""
    unknown = blob("a/b", NOW)
    unknown.time_created = None
    bucket = Mock()
    bucket.list_blobs.return_value = [unknown]

    with pytest.raises(ValueError, match="creation"):
        list(delete_owner_objects(bucket, "a/b", NOW))
    unknown.delete.assert_not_called()


def test_generation_race_keeps_request_pending() -> None:
    """An object replaced after listing must not be deleted without reinspection."""
    from google.api_core.exceptions import PreconditionFailed

    changed = blob("a/b", NOW - timedelta(seconds=1))
    changed.delete.side_effect = PreconditionFailed("generation changed")
    bucket = Mock()
    bucket.list_blobs.return_value = [changed]

    with pytest.raises(PreconditionFailed):
        list(delete_owner_objects(bucket, "a/b", NOW))


def test_index_insert_checks_tombstones_in_the_same_statement() -> None:
    """A tombstoned owner must be excluded by the insertion statement itself."""
    from sqlalchemy.dialects import postgresql

    row = {
        "object_name": "users/deleted/sessions/a/call.json.gz",
        "call_id": "call",
        "user_id": "deleted",
        "key_kind": "se",
        "status": "success",
    }
    sql = str(call_record_insert([row]).compile(dialect=postgresql.dialect())).lower()
    assert "insert into gateway_call_records" in sql
    assert "not (exists" in sql or "not exists" in sql
    assert "identities" in sql and "identity_deletions" in sql
    assert "identities.user_id = call_notices.user_id" in sql
    assert "identities.provider = identity_deletions.provider" in sql
    assert "identities.subject = identity_deletions.subject" in sql
    assert "on conflict" in sql


async def test_post_commit_check_queues_deletion_for_a_new_tombstone() -> None:
    """A tombstone committed after the insert is caught by the event's fresh read."""
    from unittest.mock import AsyncMock

    from ge_worker.batch_events import CallRecordNotice, queue_tombstoned_records

    session = Mock()
    session.scalars = AsyncMock(return_value=["deleted"])
    session.execute = AsyncMock()
    notice = CallRecordNotice(
        "users/deleted/sessions/a/call.json.gz",
        (("user_id", "deleted"),),
        10,
    )

    await queue_tombstoned_records(session, {notice})

    assert session.scalars.await_count == 1
    assert session.execute.await_count == 2
    assert "gateway_call_deletions" in str(session.execute.await_args.args[0]).lower()


async def test_tombstone_reconcile_queues_owner_cleanup() -> None:
    """The existing reconcile re-enqueues a tombstoned owner's missed cleanup."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import reconcile_tombstones

    session = Mock()
    session.scalars = AsyncMock(return_value=["deleted"])
    session.execute = AsyncMock()

    assert await reconcile_tombstones(session) == 1
    assert session.scalars.await_count == 1
    assert session.execute.await_count == 1


async def test_post_commit_check_runs_after_index_commit_before_ack() -> None:
    """The second tombstone read sees commits that raced the index statement."""
    from unittest.mock import AsyncMock, call

    from ge_worker.batch_events import EventConsumer, Received, Route

    calls = Mock()
    session = Mock()
    session.commit = AsyncMock(side_effect=lambda: calls("commit"))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    store = AsyncMock(side_effect=lambda *_: calls("insert"))
    after = AsyncMock(side_effect=lambda *_: calls("recheck"))
    route = Route(
        "calls", lambda _message: "owner", (), store=store, after_commit=after
    )
    subscription = Mock()
    subscription.ack = AsyncMock(side_effect=lambda *_: calls("ack"))
    subscription.nack = AsyncMock()
    consumer = EventConsumer(lambda: session, "test", AsyncMock(), [])

    await consumer.handle(route, subscription, [Received("ack", {}, b"")])

    assert calls.call_args_list == [
        call("insert"),
        call("commit"),
        call("recheck"),
        call("commit"),
        call("ack"),
    ]


async def test_a_notice_with_no_usable_creation_time_is_stored_and_acked() -> None:
    """Redelivery repeats the same payload, so a notice whose creation time is missing
    or naive is stored without one for the backfill to fill, and acked."""
    import json
    from unittest.mock import AsyncMock

    from ge_worker.batch_events import (
        EventConsumer,
        Received,
        Route,
        call_record_notice,
    )

    meta = {"user_id": "owner", "call_id": "c", "status": "ok", "key_kind": "se"}
    batch = [
        Received(
            ack_id,
            {"eventType": "OBJECT_FINALIZE", "objectId": f"users/owner/{ack_id}"},
            json.dumps({"metadata": meta, **time}).encode(),
        )
        for ack_id, time in (
            ("missing", {}),
            ("naive", {"timeCreated": "2026-12-01T00:00:00"}),
        )
    ]
    session = Mock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    store = AsyncMock()
    subscription = Mock()
    subscription.ack = AsyncMock()
    subscription.nack = AsyncMock()
    route = Route("calls", call_record_notice, (), store=store)
    consumer = EventConsumer(lambda: session, "test", AsyncMock(), [])

    await consumer.handle(route, subscription, batch)

    subscription.ack.assert_awaited_once_with(["missing", "naive"])
    subscription.nack.assert_not_awaited()
    stored = store.await_args.args[1]
    assert {(n.object_name, n.object_created_at) for n in stored} == {
        ("users/owner/missing", None),
        ("users/owner/naive", None),
    }


async def test_a_message_its_parser_rejects_is_acked_with_the_rest() -> None:
    """A parser returns None for a malformed message, so it is acked with the rest."""
    from unittest.mock import AsyncMock

    from ge_worker.batch_events import EventConsumer, Received, Route

    def parse(message: Received) -> str | None:
        """Name a row for a good message, None for the malformed one."""
        if message.ack_id == "bad":
            return None
        return "row"

    batch = [Received(ack_id, {}, b"") for ack_id in ("good", "bad")]
    session = Mock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    store = AsyncMock()
    subscription = Mock()
    subscription.ack = AsyncMock()
    subscription.nack = AsyncMock()
    consumer = EventConsumer(lambda: session, "test", AsyncMock(), [])

    await consumer.handle(Route("jobs", parse, (), store=store), subscription, batch)

    store.assert_awaited_once_with(session, {"row"})
    subscription.ack.assert_awaited_once_with(["good", "bad"])
    subscription.nack.assert_not_awaited()


async def test_request_deletion_is_durable_and_cannot_hide_an_account_tombstone() -> (
    None
):
    """A new request writes a pending cutoff without clearing account deletion, and an
    older request committing late never narrows the stored cutoff."""
    from unittest.mock import AsyncMock

    from ge_api.services.gateway_call_deletion import request_call_deletion

    session = Mock()
    output = Mock()
    output.scalar_one.return_value = 7
    session.execute = AsyncMock(return_value=output)
    assert await request_call_deletion(session, "owner", NOW) == 7
    statement = str(session.execute.await_args.args[0]).lower()
    assert "insert into gateway_call_deletions" in statement
    assert "on conflict" in statement
    assert "pending" in statement
    assert "account_deleted =" not in statement
    assert "cutoff = greatest(gateway_call_deletions.cutoff, " in statement
    assert "returning gateway_call_deletions.generation" in statement


async def test_missing_bucket_keeps_the_request_pending() -> None:
    """No configured bucket is a retryable failure, never a completed deletion."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    session = Mock()
    session.get = AsyncMock(
        return_value=Mock(
            user_id="owner", cutoff=NOW, pending=True, account_deleted=False
        )
    )
    session.execute = AsyncMock()
    with pytest.raises(RuntimeError, match="bucket"):
        await settle_deletion(session, "owner", None)
    session.execute.assert_not_awaited()


async def test_failed_storage_delete_does_not_mark_request_complete() -> None:
    """A forbidden object removal leaves both the index and request in place."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    item = blob("owner", NOW - timedelta(seconds=1))
    item.delete.side_effect = Forbidden("no access")
    bucket = Mock()
    bucket.list_blobs.return_value = [item]
    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(
            user_id="owner", cutoff=NOW, pending=True, account_deleted=False
        )
    )
    session.execute = AsyncMock()
    with pytest.raises(Forbidden):
        await settle_deletion(session, "owner", bucket)
    session.execute.assert_not_awaited()


def test_call_records_bucket_comes_from_subscription_project() -> None:
    """The subscription and bucket are created together in the gateway project."""
    from ge_worker.call_record_config import bucket_name_for_subscription

    assert (
        bucket_name_for_subscription("projects/project-a/subscriptions/calls-prod")
        == "project-a-gateway-calls"
    )
    assert bucket_name_for_subscription(None) is None
    assert bucket_name_for_subscription("malformed") is None


async def test_request_endpoint_records_caller_and_returns_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint only asks for the authenticated owner's records."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import settings

    saved = AsyncMock(return_value=7)
    monkeypatch.setattr(settings, "request_call_deletion", saved)
    session = Mock()
    session.scalar = AsyncMock(return_value="owner")
    session.commit = AsyncMock()
    result = await settings.delete_gateway_calls(
        SimpleNamespace(user_id="owner"), session
    )
    assert result.requested is True
    assert result.pending is True
    assert result.generation == 7
    assert saved.await_args.args[:2] == (session, "owner")
    session.commit.assert_awaited_once()


async def test_status_endpoint_shows_pending_until_worker_finishes() -> None:
    """A request that has not been settled is never presented as deleted, and only
    the caller's own request is read."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.db.tables.gateway_routes import GatewayCallDeletion
    from ge_api.routers.settings import read_gateway_call_deletion

    session = Mock()
    session.get = AsyncMock(return_value=SimpleNamespace(pending=True, generation=0))
    result = await read_gateway_call_deletion(SimpleNamespace(user_id="owner"), session)
    assert (result.requested, result.pending, result.generation) == (True, True, 0)
    session.get.assert_awaited_once_with(GatewayCallDeletion, "owner")
    session.get.return_value = SimpleNamespace(pending=False, generation=1)
    result = await read_gateway_call_deletion(SimpleNamespace(user_id="owner"), session)
    assert (result.requested, result.pending, result.generation) == (True, False, 1)
    session.get.return_value = None
    result = await read_gateway_call_deletion(SimpleNamespace(user_id="owner"), session)
    assert (result.requested, result.pending, result.generation) == (False, False, None)


def test_index_insert_also_guards_a_users_deletion_cutoff() -> None:
    """A delayed finalize for a deleted object cannot restore its index row."""
    from sqlalchemy.dialects import postgresql

    row = {
        "object_name": "users/owner/sessions/a/call.json.gz",
        "call_id": "call",
        "user_id": "owner",
        "key_kind": "se",
        "status": "success",
        "object_created_at": NOW,
    }
    sql = str(call_record_insert([row]).compile(dialect=postgresql.dialect())).lower()
    assert "gateway_call_deletions" in sql
    assert "cutoff" in sql
    assert "object_created_at" in sql
    assert "<= gateway_call_deletions.cutoff" in sql
    assert "gateway_call_deletions.user_id = call_notices.user_id" in sql


async def test_post_commit_requeues_a_manual_deletion_after_a_late_notice() -> None:
    """The second check includes manual cutoff requests as well as tombstones."""
    from unittest.mock import AsyncMock

    from ge_worker.batch_events import CallRecordNotice, queue_tombstoned_records

    session = Mock()
    session.scalars = AsyncMock(return_value=[])
    session.execute = AsyncMock()
    notice = CallRecordNotice(
        "users/owner/sessions/a/call.json.gz", (("user_id", "owner"),), 10, NOW
    )
    await queue_tombstoned_records(session, {notice})
    statements = [str(call.args[0]).lower() for call in session.execute.await_args_list]
    assert any(
        "update gateway_call_deletions" in statement and "cutoff" in statement
        for statement in statements
    )


async def test_post_commit_requeues_any_deletion_for_a_timeless_notice() -> None:
    """A notice with no creation time is indexed under any cutoff, so every deletion
    request of its owner is marked pending, whatever its cutoff."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_worker.batch_events import CallRecordNotice, queue_tombstoned_records

    session = Mock()
    session.scalars = AsyncMock(return_value=[])
    session.execute = AsyncMock()
    notice = CallRecordNotice(
        "users/owner/sessions/a/call.json.gz", (("user_id", "owner"),), 10, None
    )
    await queue_tombstoned_records(session, {notice})
    [update] = [
        str(
            call.args[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).lower()
        for call in session.execute.await_args_list
        if "update gateway_call_deletions" in str(call.args[0]).lower()
    ]
    assert "user_id = 'owner'" in update
    assert "cutoff" not in update and "account_deleted" not in update


def test_expired_notice_can_be_indexed_for_cleanup() -> None:
    """An expired or timeless notice stays indexed until cleanup settles it: a time is
    compared only with a deletion request's cutoff, and a missing one is not refused."""
    from sqlalchemy.sql import operators, visitors
    from sqlalchemy.sql.elements import BinaryExpression

    row = {"object_name": "users/owner/x", "user_id": "owner", "object_created_at": NOW}
    statement = call_record_insert([row])
    compared = {
        (node.operator, str(node.right))
        for node in visitors.iterate(statement.select, {"column_collections": False})
        if isinstance(node, BinaryExpression) and "object_created_at" in str(node.left)
    }
    assert compared == {(operators.le, "gateway_call_deletions.cutoff")}


def test_nullable_values_are_cast_to_their_database_column_types() -> None:
    """An all-null optional column must still insert as a timestamp or integer."""
    from sqlalchemy.dialects import postgresql

    row = {
        "object_name": "users/u/a",
        "user_id": "u",
        "object_created_at": None,
        "duration_ms": None,
    }
    sql = str(call_record_insert([row]).compile(dialect=postgresql.dialect())).lower()
    assert "cast(call_notices.object_created_at as timestamp with time zone)" in sql
    assert "cast(call_notices.duration_ms as bigint)" in sql


async def test_completion_is_fenced_by_request_generation() -> None:
    """A notice that requeues during cleanup must not be cleared by the old pass."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(
            user_id="owner",
            cutoff=NOW,
            pending=True,
            account_deleted=False,
            generation=7,
        )
    )
    session.scalars = AsyncMock(return_value=[])
    session.execute = AsyncMock(return_value=empty_result())
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    statement = session.execute.await_args.args[0]
    assert "gateway_call_deletions.generation" in str(statement).lower()
    assert 7 in statement.compile().params.values()


async def test_a_changed_request_keeps_progress_and_queues_its_own_ask() -> None:
    """A zero-row fence keeps the committed index cleanup and queues the newer request,
    so a repeated deletion POST costs one more pass, not a failed retry of this one."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    events = Mock()
    events.commit = AsyncMock()
    events.execute = AsyncMock(return_value=empty_result(0))
    session = Mock(commit=events.commit, execute=events.execute)
    session.get = AsyncMock(
        return_value=Mock(
            user_id="owner",
            cutoff=NOW,
            pending=True,
            account_deleted=False,
            generation=7,
        )
    )
    session.scalars = AsyncMock(return_value=["users/owner/gone.json.gz"])
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    steps = [
        str(call.args[0]).split()[0].lower() if name == "execute" else name
        for name, call in ((c[0], c) for c in events.mock_calls)
    ]
    assert steps == ["commit", "commit", "delete", "commit", "update", "insert"]
    ask = events.execute.await_args.args[0].compile().params
    assert (ask["kind"], ask["subject"]) == ("delete", "owner")


@pytest.mark.parametrize(
    ("cutoff", "account_deleted", "scoped"),
    [(NOW, False, True), (NOW, True, False), (None, False, False)],
    ids=["cutoff", "account", "everything"],
)
async def test_the_absence_check_reads_only_rows_the_request_deletes(
    cutoff: datetime | None, account_deleted: bool, scoped: bool
) -> None:
    """A cutoff request checks rows at or before it, or with no time yet; retained
    records are never listed again, while a full deletion still checks every row."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_worker.call_record_deletion import settle_deletion

    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(
            user_id="owner",
            cutoff=cutoff,
            pending=True,
            account_deleted=account_deleted,
            generation=7,
        )
    )
    session.scalars = AsyncMock(return_value=[])
    session.execute = AsyncMock(return_value=empty_result())
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    query = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(query).lower().split())
    created = "gateway_call_records.object_created_at"
    covered = f"{created} is null or {created} <= "
    assert (covered in sql, NOW in query.params.values()) == (scoped, scoped)


def test_recovery_selects_only_missing_requests_or_surviving_index_rows() -> None:
    """Completed tombstones with no surviving index row cause no repeated scan."""
    from ge_worker.call_record_deletion import tombstones_requiring_recovery

    sql = str(tombstones_requiring_recovery()).lower()
    assert "identity_deletions" in sql
    assert "gateway_call_deletions" in sql
    assert "gateway_call_records" in sql
    assert "not (exists" in sql or "not exists" in sql


def test_recovery_does_not_requeue_already_pending_requests() -> None:
    """The sync queue retries failures; reconcile does not rewrite pending rows."""
    from ge_worker.call_record_deletion import tombstones_requiring_recovery

    sql = str(tombstones_requiring_recovery()).lower()
    assert "gateway_call_deletions.pending is false" in sql


async def test_legacy_backfill_uses_storage_creation_time_not_index_time() -> None:
    """A record indexed late keeps the object's actual, earlier creation time."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import backfill_creation_times

    bucket = Mock()
    stored = blob("owner", NOW - timedelta(days=20))
    stored.name = "users/owner/sessions/s/call.json.gz"
    bucket.list_blobs.return_value = [stored]
    session = Mock()
    session.execute = AsyncMock(
        side_effect=[Mock(all=lambda: [(stored.name, "owner")]), Mock()]
    )
    session.commit = AsyncMock()
    await backfill_creation_times(session, bucket)
    statement = session.execute.await_args.args[0]
    assert NOW - timedelta(days=20) in statement.compile().params.values()
    assert session.commit.await_count == 2


async def test_legacy_backfill_keeps_unreadable_rows_for_failure_retry() -> None:
    """A failed metadata read never writes a guessed time or completes the ask."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import backfill_creation_times

    bucket = Mock()
    bucket.list_blobs.side_effect = Forbidden("no access")
    session = Mock()
    session.commit = AsyncMock()
    session.execute = AsyncMock(
        return_value=Mock(all=lambda: [("users/owner/x", "owner")])
    )
    session.rollback = AsyncMock()
    with pytest.raises(RuntimeError, match="pending"):
        await backfill_creation_times(session, bucket)
    assert session.execute.await_count == 1


def test_expiry_work_uses_object_time_and_durable_asks() -> None:
    """The reconcile queues expired rows once and never lists a bucket."""
    from ge_worker.call_record_deletion import expiry_asks

    statement = expiry_asks(NOW)
    sql = str(statement).lower()
    assert "gateway_call_records.object_created_at" in sql
    assert "gateway_call_work" in sql and "not (exists" in sql
    assert NOW in statement.compile().params.values()


async def test_expired_notice_is_indexed_and_queued_before_ack(monkeypatch) -> None:
    """An old first notice must leave a durable route to the storage object."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_worker import settings
    from ge_worker.batch_events import CallRecordNotice, store_call_records

    monkeypatch.setattr(
        settings,
        "get_worker_settings",
        lambda: SimpleNamespace(gateway_calls_retention_days=30),
    )
    notice = CallRecordNotice(
        "users/u/c",
        tuple(
            sorted(
                {
                    "user_id": "u",
                    "call_id": "c",
                    "status": "ok",
                    "key_kind": "saved",
                }.items()
            )
        ),
        1,
        NOW - timedelta(days=90),
    )
    session = Mock(execute=AsyncMock(return_value=empty_result()))

    await store_call_records(session, {notice})

    statements = [str(call.args[0]).lower() for call in session.execute.await_args_list]
    assert len(statements) == 2
    assert "insert into gateway_call_records" in statements[0]
    assert "insert into gateway_call_work" in statements[1]
    queued = (
        session.execute.await_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    assert ["users/u/c"] in queued.params.values()


async def test_expiry_deletes_only_the_named_expired_generation() -> None:
    """A queued expiry lists only its exact name and verifies the stored object."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_expiry

    created = NOW - timedelta(days=20)
    record = Mock(user_id="owner", object_created_at=created)
    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(return_value=record)
    session.execute = AsyncMock(return_value=empty_result())
    stored = blob("owner", created)
    bucket = Mock()
    stored.name = "users/owner/x"
    bucket.list_blobs.return_value = [stored]
    await settle_expiry(session, "users/owner/x", bucket, NOW)
    bucket.list_blobs.assert_called_once_with(prefix="users/owner/x")
    stored.delete.assert_called_once_with(if_generation_match=7)
    assert (
        "delete from gateway_call_records"
        in str(session.execute.await_args.args[0]).lower()
    )


@pytest.mark.parametrize(
    ("owner", "created"),
    [("owner", NOW + timedelta(seconds=1)), ("other", NOW - timedelta(days=20))],
    ids=["recreated", "another-owner"],
)
async def test_expiry_refuses_to_delete_a_replaced_object(
    owner: str, created: datetime
) -> None:
    """An object recreated after indexing, or now owned by someone else, stays
    untouched and the ask retries."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_expiry

    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(user_id="owner", object_created_at=NOW - timedelta(days=20))
    )
    session.execute = AsyncMock()
    stored = blob(owner, created)
    bucket = Mock()
    stored.name = "users/owner/x"
    bucket.list_blobs.return_value = [stored]
    with pytest.raises(RuntimeError, match="changed"):
        await settle_expiry(session, "users/owner/x", bucket, NOW)
    stored.delete.assert_not_called()
    session.execute.assert_not_awaited()


def test_record_work_is_isolated_from_the_legacy_gateway_sync_table() -> None:
    """An old worker that consumes gateway_sync_asks cannot consume record work."""
    from ge_worker.call_record_deletion import expiry_asks

    sql = str(expiry_asks(NOW)).lower()
    assert "insert into gateway_call_work" in sql
    assert "gateway_sync_asks" not in sql


def _record_work_migration_sql() -> str:
    """The deletion migration's upgrade SQL, lowercased with whitespace collapsed."""
    import importlib.util
    from pathlib import Path
    from unittest.mock import patch

    path = (
        Path(__file__).resolve().parents[2]
        / "api/migrations/versions/20261201_gateway_call_deletion.py"
    )
    spec = importlib.util.spec_from_file_location("gateway_deletion_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with (
        patch.object(module.op, "execute") as execute,
        patch.object(module.op, "create_table"),
        patch.object(module.op, "add_column"),
        patch.object(module.op, "create_index"),
        patch.object(module.op, "f", side_effect=str),
    ):
        module.upgrade()
    return " ".join(
        " ".join(str(call.args[0]) for call in execute.call_args_list).lower().split()
    )


def test_record_work_migration_wakes_the_existing_gateway_subject() -> None:
    """Each new record ask notifies the existing gateway-sync event subject."""
    statements = _record_work_migration_sql()
    assert "gateway_call_work" in statements
    assert "pg_notify('ge_worker_queues', 'queue:gateway-sync')" in statements
    assert "when (new.object_created_at is null)" in statements
    assert "where provider = new.provider and subject = new.subject" in statements
    assert "account_deleted = true, pending = true" in statements


def test_every_deletion_update_raises_its_generation() -> None:
    """Each update of a deletion request adds one to its generation, so an older pass's
    compare-and-set cannot settle work a late notice queued again."""
    statements = _record_work_migration_sql()
    assert (
        "create trigger gateway_call_deletion_generation before update on "
        "gateway_call_deletions for each row execute function "
        "gateway_call_deletion_generation()"
    ) in statements
    start = statements.index("create function gateway_call_deletion_generation()")
    body = statements[start : statements.index("end; $$", start)]
    assert "new.generation := old.generation + 1" in body


def test_a_repeated_ask_adds_no_row_while_one_waits() -> None:
    """Repeated deletion requests for one user queue one work row, not one each."""
    statements = _record_work_migration_sql()
    assert (
        "select 'delete', new.user_id where not exists ( select 1 from "
        "gateway_call_work where kind = 'delete' and subject = new.user_id)"
    ) in statements


def test_a_legacy_insert_mid_backfill_queues_its_own_ask() -> None:
    """A NULL-time insert during a pass adds a row the drain did not read and delete."""
    statements = _record_work_migration_sql()
    start = statements.index("create function gateway_call_record_missing_time()")
    body = statements[start : statements.index("end; $$", start)]
    assert "values ('backfill', 'legacy')" in body
    assert "not exists" not in body


def test_metadata_listing_requires_exact_name_not_just_prefix() -> None:
    """A longer object sharing a prefix cannot stand in for the requested object."""
    from ge_worker.call_record_deletion import exact_object

    wrong = blob("owner", NOW)
    wrong.name = "users/owner/call-extra"
    wanted = blob("owner", NOW)
    wanted.name = "users/owner/call"
    bucket = Mock()
    bucket.list_blobs.return_value = [wrong, wanted]
    assert exact_object(bucket, "users/owner/call") is wanted
    bucket.list_blobs.assert_called_once_with(prefix="users/owner/call")
    bucket.list_blobs.return_value = [wrong]
    assert exact_object(bucket, "users/owner/call") is None


async def test_deletion_ends_read_transaction_before_storage_io() -> None:
    """A long bucket operation cannot leave the read transaction idle in Cloud SQL."""
    from unittest.mock import AsyncMock, call

    from ge_worker.call_record_deletion import settle_deletion

    events = Mock()
    session = Mock()
    session.get = AsyncMock(
        return_value=Mock(cutoff=NOW, pending=True, account_deleted=False, generation=1)
    )
    session.scalars = AsyncMock(return_value=[])
    session.commit = AsyncMock(side_effect=lambda: events("commit"))
    session.execute = AsyncMock(return_value=empty_result())
    bucket = Mock()
    bucket.list_blobs.side_effect = lambda **_: (events("storage"), [])[1]
    await settle_deletion(session, "owner", bucket)
    assert events.call_args_list[0:2] == [call("commit"), call("storage")]


async def test_account_deletion_removes_records_on_both_sides_of_cutoff() -> None:
    """An account tombstone removes all owned records, including later uploads."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    older = blob("owner", NOW - timedelta(seconds=1))
    newer = blob("owner", NOW + timedelta(seconds=1))
    bucket = Mock()
    bucket.list_blobs.return_value = [older, newer]
    session = Mock()
    session.get = AsyncMock(
        return_value=Mock(cutoff=NOW, pending=True, account_deleted=True, generation=1)
    )
    session.scalars = AsyncMock(return_value=[])
    session.commit = AsyncMock()
    session.execute = AsyncMock(return_value=empty_result())

    await settle_deletion(session, "owner", bucket)

    older.delete.assert_called_once_with(if_generation_match=7)
    newer.delete.assert_called_once_with(if_generation_match=7)


async def test_slow_record_work_does_not_hold_gateway_revocations() -> None:
    """A blocked storage handler runs separately from the existing key consumer."""
    import asyncio
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from ge_api.services.se_key_access import drain_sync_asks
    from ge_worker.call_record_deletion import drain_record_work

    blocked = asyncio.Event()
    entered = asyncio.Event()
    record_read = Mock()
    record_read.execute = AsyncMock(
        return_value=Mock(all=lambda: [("delete", "owner", [1])])
    )
    record_write = Mock()
    record_write.execute = AsyncMock()
    record_write.commit = AsyncMock()
    record_sessions = iter((record_read, record_write))

    @asynccontextmanager
    async def records():
        """Supply the two mocked record-work sessions."""
        yield next(record_sessions)

    async def storage(_session, _kind, _subject):
        """Keep storage work in flight until the revocation has run."""
        entered.set()
        await blocked.wait()

    work = asyncio.create_task(drain_record_work(records, storage))
    await entered.wait()
    try:
        sync_read = Mock()
        sync_read.execute = AsyncMock(return_value=Mock(all=lambda: []))

        @asynccontextmanager
        async def sync_sessions():
            """Supply the mocked legacy key-consumer session."""
            yield sync_read

        assert await drain_sync_asks(
            sync_sessions, Mock(), Mock(), byok_enabled=False
        ) == (False, False)
        assert not work.done()
    finally:
        blocked.set()
        await work


def test_index_cleanup_uses_one_array_parameter_for_large_histories() -> None:
    """Deletion does not exceed asyncpg's bind limit when an owner has many calls."""
    from sqlalchemy.dialects import postgresql

    from ge_worker.call_record_deletion import missing_rows_delete

    names = [f"users/owner/{n}" for n in range(32768)]
    compiled = missing_rows_delete("owner", names).compile(dialect=postgresql.dialect())
    assert any(value == names for value in compiled.params.values())
    assert len(compiled.params) < 10
    assert "ANY" in str(compiled)


def retention_file(monkeypatch: pytest.MonkeyPatch, folder: Path, days: object) -> None:
    """Point the worker at a file shaped as the shipped one, holding *days*."""
    from ge_worker import call_record_config

    path = folder / "call_record_retention.json"
    path.write_text(json.dumps({"days": days}))
    monkeypatch.setattr(call_record_config, "RETENTION_FILE", path)


@pytest.mark.parametrize("days", [0, "30", True], ids=["zero", "text", "boolean"])
def test_retention_zero_is_rejected_instead_of_disabling_expiry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, days: object
) -> None:
    """An explicitly invalid retention length cannot silently become unset."""
    from ge_worker.settings import WorkerSettings

    retention_file(monkeypatch, tmp_path, days)
    with pytest.raises(ValueError, match="positive"):
        WorkerSettings(_env_file=None, gateway_calls_bucket="p-gateway-calls")


def test_retention_comes_from_the_file_terraform_reads_not_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bucket's lifecycle rule and the worker's expiry share one file, so the
    environment can no longer set a second retention."""
    from ge_worker.call_record_config import RETENTION_FILE, retention_days
    from ge_worker.settings import WorkerSettings

    assert RETENTION_FILE.is_file()
    assert retention_days() == 30
    monkeypatch.setenv("GE_WORKER_GATEWAY_CALLS_RETENTION_DAYS", "7")
    retention_file(monkeypatch, tmp_path, 30)
    settings = WorkerSettings(_env_file=None, gateway_calls_bucket="p-gateway-calls")
    assert settings.gateway_calls_retention_days == 30


@pytest.mark.parametrize(
    "source",
    [
        {},
        {"gateway_calls_subscription": "call-records"},
        {"gateway_calls_subscription": "projects/p/subscriptions/calls"},
        {"gateway_calls_bucket": "p-gateway-calls"},
    ],
    ids=["unset", "malformed", "subscription", "bucket"],
)
def test_worker_settings_load_without_a_bucket_when_retention_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: dict[str, str]
) -> None:
    """Billing jobs and local workers start even without a call-record bucket."""
    from ge_worker.settings import WorkerSettings

    for name in ("SUBSCRIPTION", "BUCKET"):
        monkeypatch.delenv(f"GE_WORKER_GATEWAY_CALLS_{name}", raising=False)
    retention_file(monkeypatch, tmp_path, 30)
    assert WorkerSettings(_env_file=None, **source).gateway_calls_retention_days == 30
    retention_file(monkeypatch, tmp_path, None)
    assert WorkerSettings(_env_file=None, **source).gateway_calls_retention_days is None


def test_deletion_routes_require_the_authenticated_principal() -> None:
    """Both registered deletion operations depend on the current-user auth guard."""
    from ge_api.deps import get_current_user
    from ge_api.routers.settings import router

    operations = [
        r for r in router.routes if r.path == "/settings/gateway-calls/deletion"
    ]
    assert {method for r in operations for method in r.methods} == {"GET", "POST"}
    for route in operations:
        assert any(dep.call is get_current_user for dep in route.dependant.dependencies)


def test_the_deletion_request_declares_its_missing_account_404() -> None:
    """The POST route's 404 for a caller with no account row is in its OpenAPI
    contract, as the gateway-calls setting route's is."""
    from fastapi import FastAPI

    from ge_api.routers.settings import router

    app = FastAPI()
    app.include_router(router)
    paths = app.openapi()["paths"]
    assert "404" in paths["/settings/gateway-calls/deletion"]["post"]["responses"]
    assert "404" in paths["/settings/gateway-calls"]["put"]["responses"]


async def test_current_user_rejects_missing_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing identity cannot satisfy the deletion routes' shared dependency."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from ge_api import deps

    services = SimpleNamespace(
        identity=SimpleNamespace(authenticate=AsyncMock(return_value=None))
    )
    monkeypatch.setattr(deps, "get_services", lambda _request: services)
    request = SimpleNamespace(headers={})
    with pytest.raises(HTTPException) as exc:
        await deps.get_current_user(request)
    assert exc.value.status_code == 401


def test_explicit_bucket_allows_cleanup_without_a_subscription() -> None:
    """An installation may name its bucket when event indexing is disabled."""
    from ge_worker.call_record_config import bucket_name_for_subscription

    assert (
        bucket_name_for_subscription(None, "project-a-gateway-calls")
        == "project-a-gateway-calls"
    )


async def test_legacy_backfill_rejects_a_different_objects_owner() -> None:
    """A replaced object cannot lend another owner's creation time to this index row."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import backfill_creation_times

    stored = blob("other", NOW)
    stored.name = "users/owner/x"
    bucket = Mock()
    bucket.list_blobs.return_value = [stored]
    session = Mock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.execute = AsyncMock(return_value=Mock(all=lambda: [(stored.name, "owner")]))
    with pytest.raises(RuntimeError, match="pending"):
        await backfill_creation_times(session, bucket)
    assert session.execute.await_count == 1


async def test_retry_removes_index_for_objects_deleted_before_a_failure() -> None:
    """A partial storage pass can be resumed without leaving its old index rows."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(cutoff=NOW, pending=True, account_deleted=False, generation=2)
    )
    session.scalars = AsyncMock(return_value=["users/owner/call"])
    session.execute = AsyncMock(return_value=empty_result())
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    statements = [str(call.args[0]).lower() for call in session.execute.await_args_list]
    assert "delete from gateway_call_records" in statements[0]
    assert "update gateway_call_deletions" in statements[1]


def _pending_deletion_session(names: list[str]) -> Mock:
    """A pending cutoff request whose index read returns these object names."""
    from unittest.mock import AsyncMock

    session = Mock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=Mock(cutoff=NOW, pending=True, account_deleted=False, generation=2)
    )
    session.scalars = AsyncMock(return_value=names)
    session.execute = AsyncMock(return_value=empty_result())
    return session


def _index_names_deleted(session: Mock) -> list[str]:
    """The object names in this session's gateway_call_records delete, if it ran one."""
    for invocation in session.execute.await_args_list:
        statement = invocation.args[0]
        if "delete from gateway_call_records" not in str(statement).lower():
            continue
        for value in statement.compile().params.values():
            if isinstance(value, list):
                return list(value)
    return []


async def test_absence_lists_an_owner_once() -> None:
    """One owner's indexed names are checked with one prefix listing, plus the delete
    pass, instead of one lookup for each name."""
    from unittest.mock import call

    from ge_worker.call_record_deletion import settle_deletion

    names = ["users/owner/a", "users/owner/b", "users/owner/c"]
    session = _pending_deletion_session(names)
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    assert bucket.list_blobs.call_args_list == [
        call(prefix="users/owner/"),
        call(prefix="users/owner/", fields="items(name),nextPageToken"),
    ]
    assert _index_names_deleted(session) == names


async def _names_dropped_when_only(present_name: str, indexed: list[str]) -> list[str]:
    """Settle a deletion whose check listing contains only this one object name."""
    from ge_worker.call_record_deletion import settle_deletion

    present = Mock()
    present.name = present_name
    session = _pending_deletion_session(indexed)
    bucket = Mock()

    def listed(prefix: str, **kwargs: object) -> list[Mock]:
        """Return the one present object on the check, and nothing on the delete
        pass."""
        if "fields" in kwargs:
            return [present]
        return []

    bucket.list_blobs.side_effect = listed
    await settle_deletion(session, "owner", bucket)
    return _index_names_deleted(session)


async def test_a_prefix_neighbor_is_a_different_object() -> None:
    """A name is absent only when that exact name is missing: a longer neighbor stays,
    and a shorter neighbor stays when only the longer name is gone."""
    short = "users/owner/a"
    long = "users/owner/ab"
    assert await _names_dropped_when_only(long, [short, long]) == [short]
    assert await _names_dropped_when_only(short, [short, long]) == [long]


async def test_the_absence_listing_pages_without_a_cap() -> None:
    """Every name the client iterator returns is present, and the check sets no page
    cap of its own."""
    from ge_worker.call_record_deletion import settle_deletion

    names = [f"users/owner/{n}" for n in range(2500)]
    session = _pending_deletion_session(names)
    bucket = Mock()

    def listed(prefix: str, **kwargs: object) -> list[Mock]:
        """Return every indexed name from the check, and nothing from the delete
        pass."""
        if "fields" not in kwargs:
            return []
        assert "max_results" not in kwargs
        found = []
        for name in names:
            item = Mock()
            item.name = name
            found.append(item)
        return found

    bucket.list_blobs.side_effect = listed
    await settle_deletion(session, "owner", bucket)
    assert bucket.list_blobs.call_count == 2
    check = bucket.list_blobs.call_args_list[1]
    assert check.kwargs["fields"] == "items(name),nextPageToken"
    assert "max_results" not in check.kwargs
    assert _index_names_deleted(session) == []


async def test_a_name_outside_the_owner_prefix_is_checked_alone() -> None:
    """A name outside the owner's prefix is looked up once by its own name."""
    from ge_worker.call_record_deletion import settle_deletion

    outside = "elsewhere/call.json.gz"
    session = _pending_deletion_session([outside])
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    prefixes = [
        invocation.kwargs.get("prefix")
        for invocation in bucket.list_blobs.call_args_list
    ]
    assert prefixes == ["users/owner/", "users/owner/", outside]
    assert "fields" not in bucket.list_blobs.call_args_list[2].kwargs
    assert _index_names_deleted(session) == [outside]


async def test_each_pass_reads_the_bucket_again() -> None:
    """A later pass sees a bucket that changed, because the listing is not kept."""
    from ge_worker.call_record_deletion import settle_deletion

    name = "users/owner/a"
    session = _pending_deletion_session([name])
    bucket = Mock()
    gone = {"value": False}

    def listed(prefix: str, **kwargs: object) -> list[Mock]:
        """The check sees the object until the test removes it between passes."""
        if "fields" not in kwargs or gone["value"]:
            return []
        item = Mock()
        item.name = name
        return [item]

    bucket.list_blobs.side_effect = listed
    await settle_deletion(session, "owner", bucket)
    assert _index_names_deleted(session) == []
    gone["value"] = True
    session.execute.reset_mock()
    await settle_deletion(session, "owner", bucket)
    assert bucket.list_blobs.call_count == 4
    assert _index_names_deleted(session) == [name]


@pytest.mark.parametrize(
    ("kind", "handler", "error"),
    [("delete", "settle_deletion", None), ("expiry", "settle_expiry", NotFound("x"))],
    ids=["settled", "raised"],
)
async def test_each_record_work_ask_closes_its_storage_client(
    monkeypatch: pytest.MonkeyPatch, kind: str, handler: str, error: Exception | None
) -> None:
    """A dropped client keeps its sockets until a full collection, so each ask closes
    the client it was given, whether its handler settles or raises."""
    from unittest.mock import AsyncMock

    import ge_worker.call_record_deletion as records

    settle = AsyncMock(side_effect=error)
    monkeypatch.setattr(records, handler, settle)
    bucket = Mock()
    if error is None:
        await records.settle_record_work(Mock(), kind, "owner", bucket, 30)
    else:
        with pytest.raises(NotFound):
            await records.settle_record_work(Mock(), kind, "owner", bucket, 30)
    assert bucket in settle.await_args.args
    bucket.client.close.assert_called_once_with()


async def test_a_refused_object_still_drops_the_rows_of_deleted_objects() -> None:
    """The pass removes and commits the rows of the owner's deleted objects before a
    refused object fails it, and leaves the request pending."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    unknown = blob(None, NOW - timedelta(seconds=1))
    owned = blob("owner", NOW - timedelta(seconds=1))
    owned.name = "users/owner/sessions/s/call.json.gz"
    events: list[str] = []
    session = Mock()
    session.commit = AsyncMock(side_effect=lambda: events.append("commit"))
    session.get = AsyncMock(
        return_value=Mock(cutoff=NOW, pending=True, account_deleted=False, generation=2)
    )
    session.scalars = AsyncMock(return_value=[owned.name])
    session.execute = AsyncMock(
        side_effect=lambda statement: (
            events.append(str(statement).lower()) or empty_result()
        )
    )
    bucket = Mock()
    # The delete pass lists the owner prefix, then the absence check lists it again.
    # The second listing must omit the object the delete pass removed.
    listings = [[unknown, owned], [unknown]]

    def listed(prefix: str, **kwargs: object) -> list[Mock]:
        """Serve the pre-delete listing once, then the listing with that object gone."""
        if prefix == "users/owner/":
            return listings.pop(0)
        return []

    bucket.list_blobs.side_effect = listed
    with pytest.raises(ValueError, match="1 object\\(s\\) refused"):
        await settle_deletion(session, "owner", bucket)
    owned.delete.assert_called_once_with(if_generation_match=7)
    removed = [
        i for i, e in enumerate(events) if "delete from gateway_call_records" in e
    ]
    assert len(removed) == 1
    # The failed ask's session closes uncommitted: only this commit keeps the removal.
    assert events[removed[0] + 1 :] == ["commit"]


# Review (#3191), shown invalid: "split this module past 1,000 lines". CLAUDE.md sets
# no file length, Code rule 12 keeps no cap without an incident, and the owner ruled
# this finding a nit (test_plugin_role_runs.py's note); each test here runs under 1 s.
async def test_the_shared_drain_deletes_only_a_settled_subjects_read_asks() -> None:
    """Key asks and record work drain through one helper: a subject that fails keeps its
    asks, and the next settles, then deletes only the ids it read, then commits."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables.gateway_routes import GatewayCallWork
    from ge_api.services.se_key_access import drain_asks_by_subject

    steps: list[str] = []
    read = Mock()
    read.execute = AsyncMock(
        return_value=Mock(all=lambda: [("delete", "a", [1]), ("delete", "b", [2, 3])])
    )
    subjects = {}
    for name in ("a", "b"):
        subjects[name] = Mock()
        subjects[name].execute = AsyncMock(
            side_effect=lambda *_, n=name: steps.append(f"delete {n}")
        )
        subjects[name].commit = AsyncMock(
            side_effect=lambda n=name: steps.append(f"commit {n}")
        )
    opened = iter((read, subjects["a"], subjects["b"]))

    @asynccontextmanager
    async def sessions():
        """Supply the read session, then each subject's own session."""
        yield next(opened)

    async def settle(_session, row):
        """Fail the first subject as a storage permission error would."""
        steps.append(f"settle {row[1]}")
        if row[1] == "a":
            raise Forbidden("no access")

    pending = Mock()
    asked = sa.select(GatewayCallWork.kind)
    assert await drain_asks_by_subject(
        sessions, asked, GatewayCallWork.work_id, settle, pending
    ) == (True, True)
    assert steps == ["settle a", "settle b", "delete b", "commit b"]
    assert pending.call_args.args[0] == ("delete", "a", [1])
    delete = subjects["b"].execute.await_args.args[0]
    compiled = delete.compile(dialect=postgresql.dialect())
    assert str(compiled).startswith("DELETE FROM gateway_call_work")
    assert [2, 3] in compiled.params.values()


async def test_a_failed_ask_stays_queued_and_the_drain_reports_failure() -> None:
    """A handler that raises removes none of its work ids, so the failure retry still
    finds the ask."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import drain_record_work

    read = Mock()
    read.execute = AsyncMock(return_value=Mock(all=lambda: [("delete", "owner", [1])]))
    write = Mock()
    write.execute = AsyncMock()
    write.commit = AsyncMock()
    sessions = iter((read, write))

    @asynccontextmanager
    async def records():
        """Supply the read session, then the ask's own session."""
        yield next(sessions)

    async def failing(_session, _kind, _subject):
        """Fail as a storage permission error would."""
        raise Forbidden("no access")

    assert await drain_record_work(records, failing) == (True, True)
    write.execute.assert_not_awaited()
    write.commit.assert_not_awaited()


async def test_the_reconcile_wake_counts_waiting_record_work() -> None:
    """Record work whose notice was lost gets the reconcile's wake, as key asks do."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from ge_api.services.se_key_access import wake_for_waiting_syncs

    session = Mock()
    session.scalar = AsyncMock(return_value=True)
    session.execute = AsyncMock()

    @asynccontextmanager
    async def begin():
        """Stand in for the session's transaction."""
        yield

    session.begin = begin

    @asynccontextmanager
    async def sessions():
        """Supply the mocked reconcile session."""
        yield session

    assert await wake_for_waiting_syncs(sessions) is True
    assert "from gateway_call_work" in str(session.scalar.await_args.args[0]).lower()
    assert "pg_notify" in str(session.execute.await_args.args[0]).lower()


@pytest.mark.parametrize(
    ("days", "subscription", "bucket", "expiries"),
    [
        (None, None, "p-gateway-calls", 0),
        (30, None, None, 0),
        (30, "call-records", None, 0),
        (30, None, "p-gateway-calls", 1),
        (30, "projects/p/subscriptions/calls", None, 1),
    ],
    ids=["unset", "no-bucket", "malformed", "bucket", "subscription"],
)
async def test_the_recovery_pass_queues_expiry_only_under_a_retention_policy(
    monkeypatch: pytest.MonkeyPatch,
    days: int | None,
    subscription: str | None,
    bucket: str | None,
    expiries: int,
) -> None:
    """Recovery queues expiry only when both retention days and a bucket exist."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_worker import call_record_deletion
    from ge_worker.service import JobService

    monkeypatch.setattr(
        call_record_deletion, "reconcile_tombstones", AsyncMock(return_value=0)
    )
    session = Mock()
    session.execute = AsyncMock()

    @asynccontextmanager
    async def begin():
        """Stand in for the session's transaction."""
        yield

    session.begin = begin

    @asynccontextmanager
    async def sessions():
        """Supply the mocked recovery session."""
        yield session

    service = SimpleNamespace(
        _sessionmaker=sessions,
        _settings=SimpleNamespace(
            gateway_calls_retention_days=days,
            gateway_calls_subscription=subscription,
            gateway_calls_bucket=bucket,
        ),
    )
    assert await JobService.reconcile_gateway_call_records(service) == 0
    assert session.execute.await_count == expiries
