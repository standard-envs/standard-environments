"""Fill older call-record metadata and seed SE run summaries; a dry run unless
`--apply` (okf/architectures/platform-gateway.md)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import GatewayCallRecord
from ge_worker.batch_events import (
    CallRecordNotice,
    _call_record_row,
    confirm_se_keys,
)
from ge_worker.gateway_key_runs import apply_call_changes, run_summary_id

#: The record object's JSON, or None when the object is gone.
Read = Callable[[str], bytes | None]
#: The callback's own record-to-metadata mapping (`ge_call_records.object_metadata`).
FieldsOf = Callable[[dict[str, Any]], dict[str, str]]

#: The index table, typed as a Table so UPDATE accepts it.
TABLE = cast(sa.Table, GatewayCallRecord.__table__)
CALLBACKS = Path(__file__).resolve().parents[4] / "infra" / "litellm" / "callbacks"
#: Nullable index columns the parsed record sets; NOT NULL ones are never rewritten.
FILLABLE = tuple(
    column.name
    for column in TABLE.columns
    if column.nullable
    and column.name not in ("object_name", "size_bytes", "created_at", "run_summary_id")
)
#: Records since #2396 carry `trace_id`, and `ended_at` when LiteLLM gives an end time;
#: a row with neither came from the old callback (other columns are NULL by kind).
OLD_CALLBACK_ROW = sa.and_(TABLE.c.ended_at.is_(None), TABLE.c.trace_id.is_(None))


@dataclass
class BackfillReport:
    """Rows read, filled, missing or unreadable, job calls linked to trials, and SE
    calls seeded into run summaries."""

    scanned: int = 0
    filled: int = 0
    missing: int = 0
    unreadable: int = 0
    trials_linked: int = 0
    calls_seeded: int = 0


def _parsed(name: str, data: bytes, fields_of: FieldsOf) -> dict[str, Any] | None:
    """The index row the live path would build from this object's metadata."""
    try:
        fields = fields_of(json.loads(data))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return _call_record_row(CallRecordNotice(name, tuple(sorted(fields.items())), None))


async def _mark_runs(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Mark locked source rows from their stored values and return the written rows."""
    source = sa.values(
        sa.column("object_name", sa.Text),
        sa.column("run_summary_id", sa.Text),
        name="marked",
    ).data([(row["object_name"], run_summary_id(row)) for row in rows])
    result = await session.execute(
        sa.update(TABLE)
        .where(TABLE.c.object_name == source.c.object_name)
        .values(run_summary_id=sa.cast(source.c.run_summary_id, sa.Text))
        .returning(TABLE)
    )
    return [dict(row) for row in result.mappings().all()]


async def _fill(session: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Fill NULL columns under source locks and update counted run contributions."""
    locked = await session.execute(
        sa.select(TABLE)
        .where(TABLE.c.object_name.in_([row["object_name"] for row in rows]))
        .order_by(TABLE.c.object_name)
        .with_for_update()
    )
    before = {row["object_name"]: dict(row) for row in locked.mappings().all()}
    rows = [row for row in rows if row["object_name"] in before]
    if not rows:
        return 0
    source = sa.values(
        sa.column("object_name", sa.Text),
        *(sa.column(name, TABLE.c[name].type) for name in FILLABLE),
        name="parsed",
    ).data([(row["object_name"], *(row[n] for n in FILLABLE)) for row in rows])
    table = TABLE
    result = await session.execute(
        sa.update(table)
        .where(
            table.c.object_name == source.c.object_name,
            sa.or_(
                *(
                    sa.and_(table.c[n].is_(None), source.c[n].is_not(None))
                    for n in FILLABLE
                )
            ),
        )
        # A column NULL in every row of a batch reads as text in VALUES; cast it back.
        .values(
            {
                n: sa.func.coalesce(table.c[n], sa.cast(source.c[n], table.c[n].type))
                for n in FILLABLE
            }
        )
        .returning(table)
    )
    filled = [dict(row) for row in result.mappings().all()]
    if filled:
        after = await _mark_runs(session, filled)
        await apply_call_changes(
            session, [before[row["object_name"]] for row in after], after
        )
    return len(filled)


async def _seed_runs(
    sessions: async_sessionmaker[AsyncSession], *, apply: bool, batch_size: int
) -> int:
    """Count existing eligible SE calls once, with one locked transaction per page."""
    seeded = 0
    cursor = ""
    while True:
        async with sessions() as session:
            result = await session.execute(
                sa.select(TABLE)
                .where(
                    TABLE.c.object_name > cursor,
                    TABLE.c.run_summary_id.is_(None),
                    TABLE.c.key_kind == "se",
                    TABLE.c.user_id != "",
                    TABLE.c.se_key_prefix.is_not(None),
                    TABLE.c.se_key_prefix != "",
                )
                .order_by(TABLE.c.object_name)
                .limit(batch_size)
                .with_for_update()
            )
            before = [dict(row) for row in result.mappings().all()]
            if not before:
                return seeded
            cursor = before[-1]["object_name"]
            after = await _mark_runs(session, before)
            await apply_call_changes(session, before, after)
            seeded += len(after)
            if apply:
                await session.commit()


#: A trial's agent windows as Harbor writes them: the trial's own `agent_execution`, and
#: each step's under `step_results` (a multi-step trial leaves its own NULL).
_WINDOWS = (
    "SELECT t.harbor_payload->'agent_execution' AS w UNION ALL"
    " SELECT s->'agent_execution' FROM jsonb_array_elements(CASE WHEN"
    " jsonb_typeof(t.harbor_payload->'step_results') = 'array'"
    " THEN t.harbor_payload->'step_results' ELSE '[]'::jsonb END) AS s"
)
_BOUND = "CAST(win.w->>'{0}_at' AS timestamptz)"
#: A scanned job call with no trial gets the one trial of its job with an agent window
#: holding its start; a start in no trial's window, or in two trials', stays NULL.
_LINK_TRIALS = sa.text(
    "UPDATE gateway_call_records AS g SET trial_id = m.trial_id FROM ("
    " SELECT g2.object_name, min(CAST(t.trial_id AS text)) AS trial_id"
    " FROM gateway_call_records AS g2 JOIN trials AS t"
    " ON CAST(t.job_id AS text) = g2.job_id"
    f" CROSS JOIN LATERAL ({_WINDOWS}) AS win"
    f" WHERE g2.started_at BETWEEN {_BOUND.format('started')}"
    f" AND {_BOUND.format('finished')}"
    " AND g2.trial_id IS NULL AND g2.key_kind = 'job'"
    " AND g2.object_name = ANY(CAST(:names AS text[]))"
    " GROUP BY g2.object_name HAVING count(DISTINCT t.trial_id) = 1"
    ") AS m WHERE g.object_name = m.object_name AND g.trial_id IS NULL"
)


async def link_trials(session: AsyncSession, names: list[str]) -> int:
    """Name the trial of each job call among *names* whose key carried none (job keys
    are minted per job), by the one agent window of its job holding the call's start."""
    result = await session.execute(_LINK_TRIALS, {"names": names})
    return cast(CursorResult[Any], result).rowcount or 0


async def backfill_call_records(
    sessions: async_sessionmaker[AsyncSession],
    read: Read,
    fields_of: FieldsOf,
    *,
    apply: bool = False,
    # Review finding declined (PR 3039, Code rule 12): it sizes each page and commit,
    # and the walk still reads every row the old callback wrote, so it caps nothing.
    batch_size: int = 500,
) -> BackfillReport:
    """Fill old callback metadata, then seed uncounted SE calls in bounded pages;
    each phase commits its batches only when apply is requested."""
    report = BackfillReport()
    after = ""
    table = TABLE
    while True:
        async with sessions() as session:
            names = list(
                await session.scalars(
                    sa.select(table.c.object_name)
                    .where(table.c.object_name > after, OLD_CALLBACK_ROW)
                    .order_by(table.c.object_name)
                    .limit(batch_size)
                )
            )
        if not names:
            report.calls_seeded = await _seed_runs(
                sessions, apply=apply, batch_size=batch_size
            )
            return report
        # The cursor, not the fills, moves the walk on, so a dry run reads no row twice.
        after = names[-1]
        report.scanned += len(names)
        blobs = await asyncio.gather(*(asyncio.to_thread(read, n) for n in names))
        rows = []
        for name, data in zip(names, blobs, strict=True):
            if data is None:
                report.missing += 1
            elif (row := _parsed(name, data, fields_of)) is None:
                report.unreadable += 1
            else:
                rows.append(row)
        async with sessions() as session:
            if rows:
                report.filled += await _fill(session, rows)
                # The run time is not a call's time, so an undated row confirms no key.
                dated = [row for row in rows if row["started_at"]]
                await confirm_se_keys(session, dated)
            # Linked in the batch's own session, so a dry run counts its own fills,
            # and only rows this walk scanned.
            # Review finding declined (follow-up r2): a filled row is not scanned again,
            # so the platform-gateway note runs this after in-flight jobs' trials land.
            report.trials_linked += await link_trials(session, names)
            if apply:
                await session.commit()


def _callback_fields() -> FieldsOf:
    """`object_metadata` from the callback file the gateway mounts, loaded by path."""
    return cast(FieldsOf, _callbacks().object_metadata)


def _callbacks() -> ModuleType:
    """The callback module the gateway mounts (`ge_call_records.py`), loaded by path."""
    sys.path.insert(0, str(CALLBACKS))
    try:
        spec = importlib.util.spec_from_file_location(
            "ge_call_records", CALLBACKS / "ge_call_records.py"
        )
        if spec is None or spec.loader is None:
            raise SystemExit(f"cannot load {CALLBACKS / 'ge_call_records.py'}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(CALLBACKS))
    return module


def _reader(bucket_name: str) -> Read:
    """Read one object from the call-records bucket; GCS ungzips it on download."""
    from google.api_core.exceptions import NotFound  # noqa: PLC0415
    from google.cloud import storage  # noqa: PLC0415

    bucket = storage.Client().bucket(bucket_name)

    def read(name: str) -> bytes | None:
        """The object's bytes, or None when it was deleted."""
        try:
            return cast(bytes, bucket.blob(name).download_as_bytes())
        except NotFound:
            return None

    return read


async def _main(argv: list[str] | None = None) -> None:
    """Run against the database the API settings name and print the report."""
    from ge_api.db.session import dispose_engine, get_sessionmaker  # noqa: PLC0415

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True, help="the call-records bucket")
    parser.add_argument(
        "--apply", action="store_true", help="commit fills and summaries"
    )
    args = parser.parse_args(argv)
    try:
        report = await backfill_call_records(
            get_sessionmaker(),
            _reader(args.bucket),
            _callback_fields(),
            apply=args.apply,
        )
    finally:
        await dispose_engine()
    mode = "applied" if args.apply else "dry run, rolled back"
    print(f"{mode}: {report}")


if __name__ == "__main__":
    asyncio.run(_main())
