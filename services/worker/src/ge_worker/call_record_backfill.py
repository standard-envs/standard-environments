"""Fill call-record index columns an older gateway callback left empty, from each
row's own object; a dry run unless `--apply` (okf/architectures/platform-gateway.md)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections.abc import Callable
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
    and column.name not in ("object_name", "size_bytes", "created_at")
)
#: Records since #2396 carry `trace_id`, and `ended_at` when LiteLLM gives an end time;
#: a row with neither came from the old callback (other columns are NULL by kind).
OLD_CALLBACK_ROW = sa.and_(TABLE.c.ended_at.is_(None), TABLE.c.trace_id.is_(None))


@dataclass
class BackfillReport:
    """Rows read, rows that gained a value, objects missing or unreadable, and job
    calls given a trial by its agent window."""

    scanned: int = 0
    filled: int = 0
    missing: int = 0
    unreadable: int = 0
    trials_linked: int = 0


def _parsed(name: str, data: bytes, fields_of: FieldsOf) -> dict[str, Any] | None:
    """The index row the live path would build from this object's metadata."""
    try:
        fields = fields_of(json.loads(data))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return _call_record_row(CallRecordNotice(name, tuple(sorted(fields.items())), None))


async def _fill(session: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Set each fillable column that is NULL and now known; a set value is kept."""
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
    )
    return cast(CursorResult[Any], result).rowcount or 0


#: A trial's agent windows as Harbor writes them: the trial's own `agent_execution`, and
#: each step's under `step_results` (a multi-step trial leaves its own NULL).
_WINDOWS = (
    "SELECT t.harbor_payload->'agent_execution' AS w UNION ALL"
    " SELECT s->'agent_execution' FROM jsonb_array_elements(CASE WHEN"
    " jsonb_typeof(t.harbor_payload->'step_results') = 'array'"
    " THEN t.harbor_payload->'step_results' ELSE '[]'::jsonb END) AS s"
)
_BOUND = "CAST(win.w->>'{0}_at' AS timestamptz)"
#: A job call with no trial gets the one trial of its job with an agent window holding
#: the call's start; a start in no trial's window, or in two trials', stays NULL.
_LINK_TRIALS = sa.text(
    "UPDATE gateway_call_records AS g SET trial_id = m.trial_id FROM ("
    " SELECT g2.object_name, min(CAST(t.trial_id AS text)) AS trial_id"
    " FROM gateway_call_records AS g2 JOIN trials AS t"
    " ON CAST(t.job_id AS text) = g2.job_id"
    f" CROSS JOIN LATERAL ({_WINDOWS}) AS win"
    f" WHERE g2.started_at BETWEEN {_BOUND.format('started')}"
    f" AND {_BOUND.format('finished')}"
    " AND g2.trial_id IS NULL AND g2.key_kind = 'job'"
    " GROUP BY g2.object_name HAVING count(DISTINCT t.trial_id) = 1"
    ") AS m WHERE g.object_name = m.object_name AND g.trial_id IS NULL"
)


async def link_trials(session: AsyncSession) -> int:
    """Name the trial of each job call whose key carried none (job keys are minted
    per job), by the one agent window of its job that holds the call's start."""
    result = await session.execute(_LINK_TRIALS)
    return cast(CursorResult[Any], result).rowcount or 0


async def backfill_call_records(
    sessions: async_sessionmaker[AsyncSession],
    read: Read,
    fields_of: FieldsOf,
    *,
    apply: bool = False,
    batch_size: int = 500,
) -> BackfillReport:
    """Walk rows the old callback wrote in object-name order, one commit per batch; a
    rerun reads only rows whose object was missing, unreadable or held neither field."""
    report = BackfillReport()
    staged: list[dict[str, Any]] = []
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
            async with sessions() as session:
                # A dry run rolled each batch back, so its link count reads the fills
                # again here (review finding 2026-11-30), and rolls them back with it.
                for start in range(0, len(staged), batch_size):
                    await _fill(session, staged[start : start + batch_size])
                report.trials_linked = await link_trials(session)
                if apply:
                    await session.commit()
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
        if not rows:
            continue
        # Review finding declined (follow-up r1, staging memory): a per-batch count
        # misses what apply links outside the walk; this is a by-hand run, not a worker.
        if not apply:
            staged.extend(rows)
        async with sessions() as session:
            report.filled += await _fill(session, rows)
            # The run time is not a call's time, so an undated row confirms no key.
            await confirm_se_keys(session, [row for row in rows if row["started_at"]])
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
    parser.add_argument("--apply", action="store_true", help="commit the fills")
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
