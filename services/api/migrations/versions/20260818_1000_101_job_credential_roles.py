"""a job carries a credential per role, because a trial needs two

Ticket 101, discovered by running 015's ladder against the vault end to end.

**One credential per job cannot express a Harbor trial.** Every apex task is
judged: the agent authenticates to drive the harness, and rewardkit then
invokes the rubric's judge, which authenticates separately and usually to a
different provider. R24 says the same thing as policy -- users hold an
Anthropic credential (Claude only via claude-code) *and* a Codex one, and the
judge runs on the second. The first vault-driven oracle rung proved it
precisely: the agent's material arrived intact ("seeded codex login cache from
CODEX_AUTH_JSON"), then rewardkit fell through to the rubric's default
`openai/gpt-5-mini` and died on `Missing credentials ... OPENAI_API_KEY`,
because nothing carried the second credential.

So `job_submissions.credential_id` becomes `job_credentials(job_id, role)`.
The column is *moved*, not duplicated: a singular column beside a join table is
two sources of truth for the same fact, and the one that gets written by the
next author is a coin flip. Existing rows migrate to `role = 'agent'`, which is
what they meant.

**`(job_id, role)` is the primary key, so a job holds at most one credential
per role.** That is the honest cardinality of a trial rather than a limit we
are imposing: there is one harness and one judge. A third role is an enum
member plus a row, which is exactly why this is a role rather than a second
nullable column named `judge_credential_id`.

`job_env` arrives in the same migration because it is the other half of the
same failure. `REWARDKIT_JUDGE=codex` selects *which* judge runs; it is a
selector, not a secret, and there was no per-job channel for it at all -- the
runner's `extra_env` existed but nothing populated it from the queue, so a job
could carry a judge credential and still not say what to use it for.

**It is a child table with real columns, not a jsonb blob, and the rule caught
the first draft.** `test_category_b_tables_have_no_jsonb` exists because
`world_settings` -- a jsonb god-object of ~40 booleans -- arrived one
convenient column at a time, and a per-job `extra_env` jsonb is precisely that
first convenient column. Real rows also make the safety property enforceable:
the CHECK below refuses every name in `PROVIDER_ENV_SURFACE`, so this channel
**cannot** become the back door that puts a plaintext token in the queue --
which is the exact thing `credential_id` was introduced to avoid. A jsonb
column could only have promised that in a docstring.

Revision ID: 101b2c3d4e5f
Revises: 101a1b2c3d4e
Create Date: 2026-08-18 10:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "101b2c3d4e5f"
down_revision: str | None = "101a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen at the time of this migration rather than imported, following 013
#: and 017: a migration describes the world it ran against.
_ROLE_LABELS = ("agent", "judge")
_ROLE = sa.Enum(*_ROLE_LABELS, name="credential_role")

#: Frozen copy of `ge_core.models.credential.PROVIDER_ENV_SURFACE`. A migration
#: describes the world it ran against; importing the live set would silently
#: rewrite this CHECK the next time a provider is added, which is the one
#: direction that could loosen it without anyone reviewing the change.
_PROVIDER_ENV_SURFACE = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_FORCE_OAUTH",
    "OPENAI_API_KEY",
    "CODEX_AUTH_JSON",
    "CODEX_AUTH_JSON_B64",
    "CODEX_ACCESS_TOKEN",
    "CODEX_FORCE_AUTH_JSON",
    "CODEX_AUTH_JSON_PATH",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def upgrade() -> None:
    _ROLE.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "job_credentials",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "role",
            postgresql.ENUM(*_ROLE_LABELS, name="credential_role", create_type=False),
            nullable=False,
        ),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name=op.f("fk_job_credentials_job_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_job_credentials_credential_id"),
            # SET NULL is impossible on a NOT NULL key column, and RESTRICT
            # would block a user erasure. CASCADE is right *here* and only
            # here: losing the link on a queued job's row costs a re-submit,
            # whereas `cost_attribution` keeps its own nullable reference so a
            # finished trial's provenance survives the credential (D14).
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("job_id", "role", name=op.f("pk_job_credentials")),
    )
    op.create_index(
        op.f("ix_job_credentials_credential_id"),
        "job_credentials",
        ["credential_id"],
        unique=False,
    )

    # Move, do not copy. Every existing value meant the agent credential.
    op.execute(
        sa.text(
            "INSERT INTO job_credentials (job_id, role, credential_id) "
            "SELECT job_id, 'agent'::credential_role, credential_id "
            "FROM job_submissions WHERE credential_id IS NOT NULL"
        )
    )
    op.drop_constraint(
        op.f("fk_job_submissions_credential_id"), "job_submissions", type_="foreignkey"
    )
    op.drop_column("job_submissions", "credential_id")

    op.create_table(
        "job_env",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name=op.f("fk_job_env_job_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("job_id", "name", name=op.f("pk_job_env")),
        # The safety property, in the schema rather than in a docstring. A raw
        # INSERT that bypasses the application still cannot put a credential
        # here, which is the only version of "non-secret channel" worth having.
        sa.CheckConstraint(
            "name NOT IN (" + ", ".join(f"'{n}'" for n in _PROVIDER_ENV_SURFACE) + ")",
            name=op.f("ck_job_env_not_a_credential"),
        ),
    )


def downgrade() -> None:
    op.drop_table("job_env")

    op.add_column(
        "job_submissions", sa.Column("credential_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_job_submissions_credential_id"),
        "job_submissions",
        "user_credentials",
        ["credential_id"],
        ["credential_id"],
        ondelete="SET NULL",
    )
    # Only the agent role fits back into a singular column; a judge credential
    # is dropped on the way down, which is what makes this a one-way design
    # decision rather than a reversible refactor.
    op.execute(
        sa.text(
            "UPDATE job_submissions SET credential_id = jc.credential_id "
            "FROM job_credentials jc "
            "WHERE jc.job_id = job_submissions.job_id AND jc.role = 'agent'"
        )
    )

    op.drop_index(
        op.f("ix_job_credentials_credential_id"), table_name="job_credentials"
    )
    op.drop_table("job_credentials")
    _ROLE.drop(op.get_bind(), checkfirst=True)
