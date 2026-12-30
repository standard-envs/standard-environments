"""Rebuild workflow picker cards when their harness release changes (STA-1917)."""

from alembic import op

revision = "ca20e829f1a4"
down_revision = "870a4f16be37"
branch_labels = None
depends_on = None

_WORKFLOW_VIEWERS = """
    OR user_id IN (SELECT user_id FROM agent_pick_cards WHERE harness = released)
    OR dirty_version IS NOT NULL
    OR cards_version IS NOT NULL
"""


def _replace_release_mark(workflow_viewers: str) -> None:
    """Keep the commit-time trigger and update the audience it marks."""
    # bounded: replaces one trigger function without executing its body.
    op.execute(f"""
CREATE OR REPLACE FUNCTION agent_card_release_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    released text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        released := OLD.harness;
    ELSE
        released := NEW.harness;
    END IF;
    IF current_setting('ge.card_release', true) = released THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('ge.card_release', released, true);
    PERFORM user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE;
    UPDATE agent_verdict_viewers SET cards_version = gen_random_uuid()
    WHERE user_id IN (SELECT user_id FROM user_plugin_picks WHERE agent = released)
    OR (
        user_id IN (SELECT user_id FROM users WHERE role IN ('admin', 'dev'))
        AND (
            EXISTS (SELECT 1 FROM plugin_settings WHERE agent = released)
            OR EXISTS (SELECT 1 FROM plugin_role_settings WHERE agent = released)
        )
    )
    {workflow_viewers};
    PERFORM pg_notify('ge_worker_queues', 'queue:agent-verdicts');
    RETURN NULL;
END;
$$
""")


def upgrade() -> None:
    """Mark matching workflow cards and builds that could first publish one."""
    _replace_release_mark(_WORKFLOW_VIEWERS)


def downgrade() -> None:
    """Restore the saved plugin pick audience."""
    _replace_release_mark("")
