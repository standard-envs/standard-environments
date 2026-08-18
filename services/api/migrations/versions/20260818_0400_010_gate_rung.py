"""one rung per gate job, so a failed nop never reaches the paid rung

SPEC 3.4. The gate's two rungs are not equivalent and 010 shipped as though they
were: a single Harbor job carrying `agents: [nop, oracle]`, both fanned out
concurrently. That is correct and it is wasteful, and the waste is the
interesting part.

nop is free. A do-nothing agent writes no answer file, so a well-authored
`tests/test.sh` short-circuits to a zero reward without ever calling a judge --
which means the nop rung can be run across an entire corpus for nothing. oracle
is not free: `solution/solve.sh` writes the gold answer, the verifier grades for
real, and any task with a rubric invokes a judge.

Running them together spends the paid rung on tasks the free rung has already
disqualified. It is also the wrong shape: the gate exists to establish that a
task is *in order before a real agent runs*, and oracle **is** a real agent.
A task where doing nothing already scores is measuring something other than the
work, so running the reference solution against it answers no question -- it
confirms, at cost, a task we had already ruled out.

So a gate becomes a ladder: one job per rung, `oracle` queued only behind a
clean `nop`. This column is what says which rung a job is.

Nullable, and NULL carries a real meaning rather than being a shrug: a run
recorded before the ladder existed, when one job carried both agents. Same
treatment 012 gave `contract_ok` -- a backfill would have to invent a rung those
rows never had, and inventing history to satisfy a NOT NULL is how an audit
trail stops being one.

Revision ID: 010b1c2d3e4f
Revises: 010a1b2c3d4e
Create Date: 2026-08-18 04:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "010b1c2d3e4f"
down_revision: str | None = "010a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Kept in step with `ge_core.models.task.GateRung`. Spelled out rather than
#: imported for the reason 009 gives: a migration is a historical record and
#: must not import a model that will keep changing.
_GATE_RUNG_LABELS = ("nop", "oracle")


def upgrade() -> None:
    rung = postgresql.ENUM(*_GATE_RUNG_LABELS, name="gate_rung")
    rung.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "validity_gate_runs",
        sa.Column("rung", rung, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("validity_gate_runs", "rung")
    postgresql.ENUM(name="gate_rung").drop(op.get_bind(), checkfirst=True)
