"""Owner deletion must never remove another owner's call record."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import Forbidden, NotFound

from ge_worker.batch_events import call_record_insert
from ge_worker.call_record_deletion import delete_owner_objects

NOW = datetime(2026, 12, 1, tzinfo=UTC)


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


async def test_request_deletion_is_durable_and_cannot_hide_an_account_tombstone() -> (
    None
):
    """A new request writes a pending cutoff without clearing account deletion."""
    from unittest.mock import AsyncMock

    from ge_api.services.gateway_call_deletion import request_call_deletion

    session = Mock()
    session.execute = AsyncMock()
    await request_call_deletion(session, "owner", NOW)
    statement = str(session.execute.await_args.args[0]).lower()
    assert "insert into gateway_call_deletions" in statement
    assert "on conflict" in statement
    assert "pending" in statement
    assert "account_deleted =" not in statement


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
    from ge_worker.call_record_deletion import bucket_name_for_subscription

    assert (
        bucket_name_for_subscription("projects/project-a/subscriptions/calls-prod")
        == "project-a-gateway-calls"
    )
    assert bucket_name_for_subscription(None) is None
    assert bucket_name_for_subscription("malformed") is None


async def test_gateway_sync_dispatches_record_deletion() -> None:
    """The existing ask consumer sends deletion work to its injected handler."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from ge_api.services.se_key_access import drain_sync_asks

    read = Mock()
    read.execute = AsyncMock(
        return_value=Mock(all=lambda: [("record_delete", "owner", None, [7])])
    )
    write = Mock()
    write.execute = AsyncMock()
    write.commit = AsyncMock()
    sessions_iter = iter((read, write))

    @asynccontextmanager
    async def sessions():
        yield next(sessions_iter)

    delete = AsyncMock()
    worked, failed = await drain_sync_asks(
        sessions, Mock(), Mock(), byok_enabled=False, record_delete=delete
    )
    assert (worked, failed) == (True, False)
    delete.assert_awaited_once_with(write, "owner")
    write.commit.assert_awaited_once()


def test_retention_disabled_does_not_touch_storage() -> None:
    """No retention period is invented while Dave's choice is pending."""
    from ge_worker.call_record_deletion import delete_expired_objects

    bucket = Mock()
    assert list(delete_expired_objects(bucket, None)) == []
    bucket.list_blobs.assert_not_called()


def test_retention_deletes_only_objects_older_than_the_cutoff() -> None:
    """The bucket's creation time, not an index timestamp, determines expiry."""
    from ge_worker.call_record_deletion import delete_expired_objects

    old = blob("owner", NOW - timedelta(seconds=1))
    recent = blob("owner", NOW + timedelta(seconds=1))
    unknown = blob("owner", NOW)
    unknown.time_created = None
    bucket = Mock()
    bucket.list_blobs.return_value = [old, recent, unknown]
    assert list(delete_expired_objects(bucket, NOW)) == [old.name]
    old.delete.assert_called_once_with(if_generation_match=7)
    recent.delete.assert_not_called()
    unknown.delete.assert_not_called()


async def test_request_endpoint_records_caller_and_returns_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint only asks for the authenticated owner's records."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import settings

    saved = AsyncMock()
    monkeypatch.setattr(settings, "request_call_deletion", saved)
    session = Mock()
    session.scalar = AsyncMock(return_value="owner")
    session.commit = AsyncMock()
    result = await settings.delete_gateway_calls(
        SimpleNamespace(user_id="owner"), session
    )
    assert result.pending is True
    assert saved.await_args.args[:2] == (session, "owner")
    session.commit.assert_awaited_once()


async def test_status_endpoint_shows_pending_until_worker_finishes() -> None:
    """A request that has not been settled is never presented as deleted."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers.settings import read_gateway_call_deletion

    session = Mock()
    session.get = AsyncMock(return_value=SimpleNamespace(pending=True))
    result = await read_gateway_call_deletion(SimpleNamespace(user_id="owner"), session)
    assert result.pending is True


async def test_retention_purges_index_only_after_storage_succeeds() -> None:
    """A failed object delete leaves its index row for the next reconcile."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import purge_retention

    old = blob("owner", NOW - timedelta(seconds=1))
    old.delete.side_effect = Forbidden("no access")
    bucket = Mock()
    bucket.list_blobs.return_value = [old]
    session = Mock()
    session.execute = AsyncMock()
    with pytest.raises(Forbidden):
        await purge_retention(session, bucket, NOW)
    session.execute.assert_not_awaited()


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


def test_index_insert_rejects_late_notices_past_retention() -> None:
    """An old finalize notice cannot bring back an index row for an expired object."""
    from sqlalchemy.dialects import postgresql

    row = {"object_name": "users/owner/x", "user_id": "owner", "object_created_at": NOW}
    statement = call_record_insert([row], retention_cutoff=NOW)
    sql = str(statement.compile(dialect=postgresql.dialect())).lower()
    assert "object_created_at" in sql and ">" in sql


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
    session.execute = AsyncMock(return_value=Mock(rowcount=1))
    bucket = Mock()
    bucket.list_blobs.return_value = []
    await settle_deletion(session, "owner", bucket)
    statement = session.execute.await_args.args[0]
    assert "gateway_call_deletions.generation" in str(statement).lower()
    assert 7 in statement.compile().params.values()


async def test_stale_completion_does_not_consume_the_requeued_request() -> None:
    """A zero-row compare-and-set is retried after a later notice changed generation."""
    from unittest.mock import AsyncMock

    from ge_worker.call_record_deletion import settle_deletion

    session = Mock()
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
    session.execute = AsyncMock(return_value=Mock(rowcount=0))
    bucket = Mock()
    bucket.list_blobs.return_value = []
    with pytest.raises(RuntimeError, match="changed"):
        await settle_deletion(session, "owner", bucket)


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
