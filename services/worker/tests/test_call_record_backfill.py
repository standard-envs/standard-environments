"""The one-shot backfill that fills call-record columns an older callback left empty."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ge_api.db.tables import (
    GatewayCallRecord,
    Job,
    JobSubmission,
    SeKeyAccess,
    Trial,
    User,
)
from ge_api.db.tables.identity import ApiKey
from ge_core.models.market import CredentialSource
from ge_core.models.user import Role
from ge_core.ports.runner import RunStatus
from ge_worker.batch_events import CallRecordNotice, _call_record_row
from ge_worker.call_record_backfill import (
    _callback_fields,
    _callbacks,
    backfill_call_records,
)

ROOT = Path(__file__).resolve().parents[3]
#: Real calls through LiteLLM 1.100.4, keys redacted (callback logbook Step 20).
EVENTS = ROOT / "packages/ge-core/tests/fixtures/gateway-call-events-2026-11-10.jsonl"
#: What the callback live from 2026-11-11 (d28a78dc0b) left out of object metadata.
LATER_FIELDS = (
    "se_key_prefix",
    "trace_id",
    "traceparent",
    "error_code",
    "first_token_at",
    "ended_at",
    "cache_read_tokens",
    "cache_write_tokens",
)
NAME = "users/live-check/sessions/unknown/20261111T022229.080884Z-dd5e9a43.json.gz"


@pytest.fixture
def sessions(isolated_engine: AsyncEngine) -> async_sessionmaker:
    """Sessions over the test's isolated database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


def _record() -> dict[str, Any]:
    """The record the callback builds for a real streamed Responses call."""
    events = (json.loads(line) for line in EVENTS.read_text().splitlines())
    kwargs = next(e for e in events if e["probe"] == "openai-responses-stream")
    return _callbacks().build_record(copy.deepcopy(kwargs["kwargs"]))


def _old_row(record: dict[str, Any]) -> dict[str, Any]:
    """The index row the 2026-11-11 callback's metadata gave this record."""
    fields = {
        k: v for k, v in _callback_fields()(record).items() if k not in LATER_FIELDS
    }
    return _call_record_row(CallRecordNotice(NAME, tuple(sorted(fields.items())), 812))


async def _seed(sessions, row: dict[str, Any]) -> None:  # noqa: ANN001
    """Index *row* and give its user an SE key that has not been confirmed."""
    async with sessions() as session:
        session.add(User(user_id="live-check", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            ApiKey(prefix="fdf8c44318fa", user_id="live-check", salt="s", key_hash="h")
        )
        await session.flush()
        session.add(
            SeKeyAccess(
                prefix="fdf8c44318fa",
                user_id="live-check",
                gateway_id="https://gw.test",
            )
        )
        await session.execute(sa.insert(GatewayCallRecord).values(row))
        await session.commit()


async def _row(sessions) -> GatewayCallRecord:  # noqa: ANN001
    """The one indexed record, read fresh."""
    async with sessions() as session:
        return (await session.scalars(sa.select(GatewayCallRecord))).one()


async def test_backfill_fills_only_empty_columns_once(sessions) -> None:  # noqa: ANN001
    """Columns the old callback left empty come from the object, a set value stays,
    the unminted SE key is confirmed, and a second run reads no row again."""
    record = _record()
    old = _old_row(record)
    old["agent"] = "set-by-hand"
    await _seed(sessions, old)
    objects = {NAME: json.dumps(record).encode()}

    report = await backfill_call_records(
        sessions, objects.get, _callback_fields(), apply=True
    )

    row = await _row(sessions)
    assert (report.scanned, report.filled, report.missing) == (1, 1, 0)
    assert row.se_key_prefix == "fdf8c44318fa"
    assert row.trace_id == "91e2dec9-a110-4ff3-97b8-dd3220f6ae4a"
    assert row.first_token_at == datetime(2026, 11, 11, 2, 22, 29, 396284, tzinfo=UTC)
    assert row.ended_at == datetime(2026, 11, 11, 2, 22, 30, 541509, tzinfo=UTC)
    assert (row.cache_read_tokens, row.cache_write_tokens) == (0, 0)
    assert (row.agent, row.size_bytes) == ("set-by-hand", 812)
    async with sessions() as session:
        minted = await session.scalar(
            sa.select(SeKeyAccess.minted_at).where(SeKeyAccess.prefix == "fdf8c44318fa")
        )
    assert minted == datetime(2026, 11, 11, 2, 22, 29, 80884, tzinfo=UTC)

    again = await backfill_call_records(
        sessions, objects.get, _callback_fields(), apply=True
    )
    assert (again.scanned, again.filled) == (0, 0)


async def test_backfill_dry_run_and_missing_object_write_nothing(sessions) -> None:  # noqa: ANN001
    """A dry run reports the fill and rolls it back; a deleted object is counted."""
    record = _record()
    await _seed(sessions, _old_row(record))
    objects = {NAME: json.dumps(record).encode()}

    dry = await backfill_call_records(sessions, objects.get, _callback_fields())
    gone = await backfill_call_records(sessions, {}.get, _callback_fields(), apply=True)

    assert (dry.filled, gone.missing, gone.filled) == (1, 1, 0)
    row = await _row(sessions)
    assert row.first_token_at is None and row.se_key_prefix is None


async def test_every_batch_is_walked_and_a_malformed_object_stops_nothing(
    sessions,  # noqa: ANN001
) -> None:
    """Review finding 2026-11-30: one row per batch, the first object not JSON; the
    walk counts it unreadable and still fills the rows in the later batches."""
    record = _record()
    old = _old_row(record)
    names = [NAME.replace(".json.gz", f"-{n}.json.gz") for n in "abc"]
    await _seed(sessions, {**old, "object_name": names[0]})
    async with sessions() as session:
        for name in names[1:]:
            await session.execute(
                sa.insert(GatewayCallRecord).values({**old, "object_name": name})
            )
        await session.commit()
    objects = {
        names[0]: b"{not json",
        **dict.fromkeys(names[1:], json.dumps(record).encode()),
    }

    report = await backfill_call_records(
        sessions, objects.get, _callback_fields(), apply=True, batch_size=1
    )

    assert (report.scanned, report.unreadable, report.filled) == (3, 1, 2)
    async with sessions() as session:
        traces = dict(
            (
                await session.execute(
                    sa.select(GatewayCallRecord.object_name, GatewayCallRecord.trace_id)
                )
            ).all()
        )
    assert traces == {
        names[0]: None,
        names[1]: "91e2dec9-a110-4ff3-97b8-dd3220f6ae4a",
        names[2]: "91e2dec9-a110-4ff3-97b8-dd3220f6ae4a",
    }


async def test_a_row_the_new_callback_wrote_without_an_end_time_is_not_read(
    sessions,  # noqa: ANN001
) -> None:
    """Review finding 2026-11-30: LiteLLM may give no numeric end time, so a new row can
    lack `ended_at`; it still carries `trace_id`, so no run reads it."""
    record = _record()
    full = _call_record_row(
        CallRecordNotice(NAME, tuple(sorted(_callback_fields()(record).items())), 812)
    )
    await _seed(sessions, {**full, "ended_at": None})

    report = await backfill_call_records(
        sessions, {NAME: json.dumps(record).encode()}.get, _callback_fields()
    )

    assert report.scanned == 0


def _window(start: str, end: str) -> dict[str, Any]:
    """A trial's Harbor payload with the agent window Harbor writes."""
    return {"agent_execution": {"started_at": start, "finished_at": end}}


async def test_a_job_call_gets_the_one_trial_whose_agent_window_holds_it(
    sessions,  # noqa: ANN001
) -> None:
    """Job keys are minted per job, so a call names no trial; the backfill names the
    trial whose agent window holds its start, and leaves a call in none or two."""
    job_id, first, second, third, steps = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    #: Harbor's multi-step shape (harbor_multi_step_v1/two_step): windows per step only.
    multi_step = {
        "agent_execution": None,
        "step_results": [
            _window("2026-11-20T11:00:00Z", "2026-11-20T11:10:00Z"),
            _window("2026-11-20T11:20:00Z", "2026-11-20T11:30:00Z"),
        ],
    }
    async with sessions() as session:
        session.add(User(user_id="dev-admin", role=Role.CONTRIBUTOR))
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.SUCCEEDED,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "codex"}]},
                max_attempts=3,
            )
        )
        await session.flush()
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=3))
        await session.flush()
        for trial_id, payload in (
            (first, _window("2026-11-20T10:00:00Z", "2026-11-20T10:10:00Z")),
            (second, _window("2026-11-20T10:20:00Z", "2026-11-20T10:40:00Z")),
            (third, _window("2026-11-20T10:30:00Z", "2026-11-20T10:50:00Z")),
            (steps, multi_step),
        ):
            session.add(
                Trial(
                    trial_id=trial_id,
                    job_id=job_id,
                    trial_name=str(trial_id),
                    task_name="acme/widget",
                    agent_name="codex",
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload=payload,
                )
            )
        for call, started in (
            ("in-first", "2026-11-20T10:05:00Z"),
            ("between", "2026-11-20T10:15:00Z"),
            ("in-two", "2026-11-20T10:35:00Z"),
            ("in-a-step", "2026-11-20T11:25:00Z"),
        ):
            await session.execute(
                sa.insert(GatewayCallRecord).values(
                    object_name=f"users/dev-admin/sessions/job-{job_id}/{call}.json.gz",
                    call_id=call,
                    user_id="dev-admin",
                    key_kind="job",
                    job_id=str(job_id),
                    status="success",
                    started_at=datetime.fromisoformat(started),
                )
            )
        await session.commit()

    report = await backfill_call_records(
        sessions, {}.get, _callback_fields(), apply=True
    )
    again = await backfill_call_records(
        sessions, {}.get, _callback_fields(), apply=True
    )

    async with sessions() as session:
        linked = dict(
            (
                await session.execute(
                    sa.select(GatewayCallRecord.call_id, GatewayCallRecord.trial_id)
                )
            ).all()
        )
    assert linked == {
        "in-first": str(first),
        "between": None,
        "in-two": None,
        "in-a-step": str(steps),
    }
    assert (report.trials_linked, again.trials_linked) == (2, 0)


async def test_a_dry_run_counts_the_links_its_own_fills_make(
    sessions,  # noqa: ANN001
) -> None:
    """Review finding 2026-11-30: a call whose start comes only from its object was
    linked by an apply run but not counted by a dry run, which rolled the start back."""
    record = _record()
    old = _old_row(record)
    start = old["started_at"]
    job_id, trial_id = uuid4(), uuid4()
    await _seed(
        sessions,
        {**old, "started_at": None, "key_kind": "job", "job_id": str(job_id)},
    )
    async with sessions() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.SUCCEEDED,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "codex"}]},
                max_attempts=3,
            )
        )
        await session.flush()
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
        await session.flush()
        session.add(
            Trial(
                trial_id=trial_id,
                job_id=job_id,
                trial_name=str(trial_id),
                task_name="acme/widget",
                agent_name="codex",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload=_window(
                    (start - timedelta(minutes=1)).isoformat(),
                    (start + timedelta(minutes=1)).isoformat(),
                ),
            )
        )
        await session.commit()
    read = {NAME: json.dumps(record).encode()}.get

    dry = await backfill_call_records(sessions, read, _callback_fields())
    unchanged = await _row(sessions)
    applied = await backfill_call_records(
        sessions, read, _callback_fields(), apply=True
    )

    assert (dry.trials_linked, applied.trials_linked) == (1, 1)
    assert (unchanged.started_at, unchanged.trial_id) == (None, None)
    assert (await _row(sessions)).trial_id == str(trial_id)


async def test_a_backfilled_call_with_no_start_confirms_no_key(
    sessions,  # noqa: ANN001
) -> None:
    """Review finding 2026-11-30: a record with no start stamped the backfill's own run
    time as its SE key's minted_at, which the minted_at IS NULL guard then kept."""
    record = {**_record(), "started_at": None}
    await _seed(sessions, _old_row(record))

    report = await backfill_call_records(
        sessions,
        {NAME: json.dumps(record).encode()}.get,
        _callback_fields(),
        apply=True,
    )

    assert report.filled == 1
    async with sessions() as session:
        minted = await session.scalar(
            sa.select(SeKeyAccess.minted_at).where(SeKeyAccess.prefix == "fdf8c44318fa")
        )
    assert minted is None


async def test_a_job_call_the_new_callback_wrote_stays_unlinked(
    sessions,  # noqa: ANN001
) -> None:
    """Review finding 2026-11-30: the link matched every job row with no trial, so a
    new call inside one trial's window was linked, though new calls are not."""
    job_id, trial_id = uuid4(), uuid4()
    async with sessions() as session:
        session.add(User(user_id="dev-admin", role=Role.CONTRIBUTOR))
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.SUCCEEDED,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "codex"}]},
                max_attempts=3,
            )
        )
        await session.flush()
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
        await session.flush()
        session.add(
            Trial(
                trial_id=trial_id,
                job_id=job_id,
                trial_name=str(trial_id),
                task_name="acme/widget",
                agent_name="codex",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload=_window("2026-11-20T10:00:00Z", "2026-11-20T10:10:00Z"),
            )
        )
        await session.execute(
            sa.insert(GatewayCallRecord).values(
                object_name=f"users/dev-admin/sessions/job-{job_id}/new.json.gz",
                call_id="new",
                user_id="dev-admin",
                key_kind="job",
                job_id=str(job_id),
                status="success",
                trace_id="5f0c6a1e-2b7d-4e4a-9a51-0d7c1b2e3f40",
                started_at=datetime.fromisoformat("2026-11-20T10:05:00Z"),
            )
        )
        await session.commit()

    report = await backfill_call_records(
        sessions, {}.get, _callback_fields(), apply=True
    )

    assert report.trials_linked == 0
    async with sessions() as session:
        linked = await session.scalar(sa.select(GatewayCallRecord.trial_id))
    assert linked is None
