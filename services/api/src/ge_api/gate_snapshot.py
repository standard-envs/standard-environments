"""Export authoritative validity-gate rows for the static diagnostics client.

The ORM's ``outcome`` property delegates to the shared gate model.  Every row
is therefore validated through :class:`ValidityGateRead` here, on the server
side, before the web build sees it.  That public model deliberately excludes
internal free-text diagnostics. The live API's safe schema-diagnostic enum is
author feedback and is also omitted here, so this snapshot transports only
categorical gate errors and check state. The JavaScript extractor never reads
trial rewards or reconstructs an outcome, and independently rejects those
live-only fields.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import dispose_engine, session_scope
from ge_api.db.tables import Task, ValidityGateResult
from ge_api.schemas import ValidityGateRead

SOURCE = "validity_gate_results via ValidityGateRead"


def _web_gate(row: ValidityGateRead) -> dict[str, Any]:
    checked_at = row.checked_at
    return {
        "taskId": str(row.task_id),
        "digest": row.digest,
        "nopReward": row.nop_reward,
        "oracleReward": row.oracle_reward,
        "nopExceptions": row.nop_exceptions,
        "oracleExceptions": row.oracle_exceptions,
        "gateError": row.gate_error.value if row.gate_error is not None else None,
        "canaryPresent": row.canary_present,
        "schemaValid": row.schema_valid,
        "qualityCheckPassed": row.quality_check_passed,
        "checkedAt": (
            checked_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if checked_at is not None
            else None
        ),
        "outcome": row.outcome.value,
        "passed": row.passed,
    }


def serialize_gate_rows(
    rows: Iterable[object], *, extracted_at: datetime | None = None
) -> dict[str, Any]:
    """Validate rows and serialize the exact web read model."""
    gates = [_web_gate(ValidityGateRead.model_validate(row)) for row in rows]
    gates.sort(key=lambda gate: (gate["taskId"], gate["digest"]))
    stamp = extracted_at or datetime.now(UTC)
    return {
        "extractedAt": stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "source": SOURCE,
        "gateRowsTotal": len(gates),
        "gateRowsNotRun": sum(gate["outcome"] == "not_run" for gate in gates),
        "gates": gates,
    }


async def build_gate_snapshot(
    session: AsyncSession, *, org: str = "apex-agents"
) -> dict[str, Any]:
    """Read the exact benchmark corpus, excluding derived fork versions."""
    rows = (
        await session.execute(
            sa.select(ValidityGateResult)
            .join(Task, Task.task_id == ValidityGateResult.task_id)
            .where(Task.org == org, Task.forked_from_digest.is_(None))
            .order_by(ValidityGateResult.task_id, ValidityGateResult.digest)
        )
    ).scalars()
    return serialize_gate_rows(rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", default="apex-agents")
    parser.add_argument("--output", type=Path)
    return parser


async def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        async with session_scope() as session:
            payload = await build_gate_snapshot(session, org=args.org)
        document = f"{json.dumps(payload, indent=2)}\n"
        if args.output is None:
            print(document, end="")
        else:
            args.output.write_text(document)
        return 0
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
