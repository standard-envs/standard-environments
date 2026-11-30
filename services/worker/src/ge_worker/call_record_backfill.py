"""Fill call-record index columns left empty by an older gateway callback, from each
row's own object. Dry run unless `--apply`:
`uv run python -m ge_worker.call_record_backfill --bucket <call-records bucket>`."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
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


@dataclass
class BackfillReport:
    """Rows read, rows that gained a value, and objects missing or unreadable."""

    scanned: int = 0
    filled: int = 0
    missing: int = 0
    unreadable: int = 0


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
        .values({n: sa.func.coalesce(table.c[n], source.c[n]) for n in FILLABLE})
    )
    return cast(CursorResult[Any], result).rowcount or 0


async def backfill_call_records(
    sessions: async_sessionmaker[AsyncSession],
    read: Read,
    fields_of: FieldsOf,
    *,
    apply: bool = False,
    batch_size: int = 500,
) -> BackfillReport:
    """Walk rows with an empty fillable column in object-name order, one commit per
    batch; a rerun writes nothing a run before it already filled."""
    report = BackfillReport()
    after = ""
    table = TABLE
    while True:
        async with sessions() as session:
            names = list(
                await session.scalars(
                    sa.select(table.c.object_name)
                    .where(
                        table.c.object_name > after,
                        sa.or_(*(table.c[n].is_(None) for n in FILLABLE)),
                    )
                    .order_by(table.c.object_name)
                    .limit(batch_size)
                )
            )
        if not names:
            return report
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
        async with sessions() as session:
            report.filled += await _fill(session, rows)
            await confirm_se_keys(session, rows)
            if apply:
                await session.commit()


def _callback_fields() -> FieldsOf:
    """`object_metadata` from the callback file the gateway mounts, loaded by path."""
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
    return cast(FieldsOf, module.object_metadata)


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
