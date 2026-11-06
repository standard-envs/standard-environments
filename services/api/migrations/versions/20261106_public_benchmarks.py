"""The public site's listing and the stored documents Zero sends to signed-out pages."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "5e1c7a90d2b4"
down_revision = "4143d196bb03"
branch_labels = None
depends_on = None

#: The status part's only writer once a pass creates it, as no public query reads a
#: stored page row; an upsert, so it waits for a pass creating the part meanwhile.
STATUS = """
CREATE OR REPLACE FUNCTION public_benchmark_status() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  flag boolean := false;
  stale boolean := false;
BEGIN
  IF TG_OP = 'DELETE' THEN
    target := OLD.settings_id;
  ELSE
    target := NEW.settings_id;
    flag := NEW.scores_updating;
    stale := NEW.scores_stale;
  END IF;
  INSERT INTO public_benchmark_parts AS p (listing_id, part, digest, value)
  SELECT l.listing_id, 'status', 'flag',
         jsonb_build_object('updating', flag, 'stale', stale)
    FROM public_benchmarks l
   WHERE l.settings_id = target
  ON CONFLICT (listing_id, part) DO UPDATE SET value = EXCLUDED.value
   WHERE p.value IS DISTINCT FROM EXCLUDED.value;
  RETURN NULL;
END $$
"""


def upgrade() -> None:
    """Create the listing and part tables and the flags' trigger."""
    op.create_table(
        "public_benchmarks",
        sa.Column(
            "listing_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("settings_id", sa.Uuid(), nullable=False),
        sa.Column("listed_by", sa.Text(), nullable=False),
        sa.Column(
            "listed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "source_digests",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            name=op.f("fk_public_benchmarks_benchmark_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["settings_id"],
            ["leaderboard_model_settings.id"],
            name=op.f("fk_public_benchmarks_settings_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("listing_id", name=op.f("pk_public_benchmarks")),
        sa.UniqueConstraint(
            "benchmark_id", name=op.f("uq_public_benchmarks_benchmark_id")
        ),
    )
    op.create_table(
        "public_benchmark_parts",
        sa.Column("listing_id", sa.Uuid(), nullable=False),
        sa.Column("part", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("value", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["listing_id"],
            ["public_benchmarks.listing_id"],
            name=op.f("fk_public_benchmark_parts_listing_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "listing_id", "part", name=op.f("pk_public_benchmark_parts")
        ),
    )
    op.execute(STATUS)
    op.execute(
        """
        CREATE TRIGGER public_benchmark_status
        AFTER UPDATE OF scores_updating, scores_stale ON analyze_model_stats
        FOR EACH ROW
        WHEN (
          OLD.scores_updating IS DISTINCT FROM NEW.scores_updating
          OR OLD.scores_stale IS DISTINCT FROM NEW.scores_stale
        )
        EXECUTE FUNCTION public_benchmark_status()
        """
    )
    # A page with no groups deletes its row and a later page inserts it again.
    op.execute(
        """
        CREATE TRIGGER public_benchmark_status_row
        AFTER INSERT OR DELETE ON analyze_model_stats
        FOR EACH ROW
        EXECUTE FUNCTION public_benchmark_status()
        """
    )


def downgrade() -> None:
    """Drop the trigger and both tables; a listing can be made again."""
    op.execute("DROP TRIGGER public_benchmark_status_row ON analyze_model_stats")
    op.execute("DROP TRIGGER public_benchmark_status ON analyze_model_stats")
    op.execute("DROP FUNCTION public_benchmark_status()")
    op.drop_table("public_benchmark_parts")
    op.drop_table("public_benchmarks")
