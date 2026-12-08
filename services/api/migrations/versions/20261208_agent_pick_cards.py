"""Store each saved plugin pick's card, and mark whose cards a commit changes (STA-230).

Marks no one: the release that brings this rebuilds every viewer, cards included.
"""

from collections.abc import Iterator

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b6d41f9c27ae"
down_revision = "e6b3f1a8d427"
branch_labels = None
depends_on = None

NOTIFY = "PERFORM pg_notify('ge_worker_queues', 'queue:agent-verdicts');"
AT_COMMIT = "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"

#: A listing request as a card reads it: a sweep's lease and retries change no card.
REQUESTS = """
CREATE FUNCTION agent_card_requests(requested jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_agg(request - ARRAY['claimed_until', 'attempts', 'last_failure'])
    FROM jsonb_array_elements(requested) AS request
$$
"""

#: Collects each written row's owner, so one mark at commit covers them all.
OWNER_WRITTEN = """
CREATE FUNCTION agent_card_owner_written() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    owner text;
    owners text[] :=
        coalesce(nullif(current_setting('ge.card_owners', true), ''), '{}')::text[];
BEGIN
    IF TG_OP = 'DELETE' THEN
        owner := OLD.user_id;
    ELSE
        owner := NEW.user_id;
    END IF;
    IF owner <> ALL (owners) THEN
        PERFORM set_config(
            'ge.card_owners', array_append(owners, owner)::text, true
        );
    END IF;
    RETURN NULL;
END;
$$
"""

#: A mark only updates: a marker inserted without a `dirty_version` reads as a built,
#: empty roster. It locks in `user_id` order, since a listing sweep writes many accounts.
OWNERS_CHANGED = f"""
CREATE FUNCTION agent_card_owners_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    owners text := nullif(current_setting('ge.card_owners', true), '');
BEGIN
    IF owners IS NULL THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('ge.card_owners', '', true);
    UPDATE agent_verdict_viewers SET cards_version = gen_random_uuid()
    WHERE user_id IN (
        SELECT user_id FROM agent_verdict_viewers
        WHERE user_id = ANY (owners::text[]) ORDER BY user_id FOR UPDATE
    );
    {NOTIFY}
    RETURN NULL;
END;
$$
"""

#: The next two lock every marker before they read who to mark, so a pick or role saved
#: meanwhile is either seen here or rebuilt after this commit.
LOCK_EVERY_MARKER = (
    "PERFORM user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE;"
)
ADMINS = "SELECT user_id FROM users WHERE role IN ('admin', 'dev')"

SHARED_CHANGED = f"""
CREATE FUNCTION agent_card_shared_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    {LOCK_EVERY_MARKER}
    UPDATE agent_verdict_viewers SET cards_version = gen_random_uuid()
    WHERE user_id IN ({ADMINS});
    {NOTIFY}
    RETURN NULL;
END;
$$
"""

#: A sync writes one harness's releases in one transaction, so its first row marks.
RELEASE_CHANGED = f"""
CREATE FUNCTION agent_card_release_changed() RETURNS trigger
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
    {LOCK_EVERY_MARKER}
    UPDATE agent_verdict_viewers SET cards_version = gen_random_uuid()
    WHERE user_id IN (SELECT user_id FROM user_plugin_picks WHERE agent = released)
    OR (
        user_id IN ({ADMINS})
        AND (
            EXISTS (SELECT 1 FROM plugin_settings WHERE agent = released)
            OR EXISTS (SELECT 1 FROM plugin_role_settings WHERE agent = released)
        )
    );
    {NOTIFY}
    RETURN NULL;
END;
$$
"""

#: In the order created; the trigger functions' names match the ones `SOURCES` gives.
FUNCTIONS = {
    "agent_card_requests(jsonb)": REQUESTS,
    "agent_card_owner_written()": OWNER_WRITTEN,
    "agent_card_owners_changed()": OWNERS_CHANGED,
    "agent_card_shared_changed()": SHARED_CHANGED,
    "agent_card_release_changed()": RELEASE_CHANGED,
}

#: Each table a card reads, what marks at commit, and what a card reads of a row. The
#: key, role, endpoint, registry and OpenRouter triggers already rebuild a viewer's cards.
SOURCES = {
    "user_plugin_picks": (
        "agent_card_owners_changed()",
        ("{}.agent", "{}.credential_id"),
    ),
    "user_cli_models": (
        "agent_card_owners_changed()",
        ("{}.versions", "agent_card_requests({}.requested)"),
    ),
    "plugin_settings": (
        "agent_card_shared_changed()",
        ("{}.agent", "{}.credential_id"),
    ),
    "plugin_role_settings": (
        "agent_card_shared_changed()",
        ("{}.agent", "{}.credential_id"),
    ),
    # Review (watch `last_seen_at` too), shown invalid: the sync time it feeds shows only
    # in the launcher's version picker, and the launcher reads no plugin pick's card.
    "harness_releases": (
        "agent_card_release_changed()",
        ("{}.published_at", "{}.withdrawn_at"),
    ),
}


def _triggers() -> Iterator[tuple[str, str, str]]:
    """Each trigger's name, table and statement: a new or deleted row marks, and an
    updated one when a value a card reads changed."""
    for table, (function, read) in SOURCES.items():
        old, new = (", ".join(read).replace("{}", side) for side in ("OLD", "NEW"))
        events = (
            ("insert_delete", "INSERT OR DELETE", ""),
            ("update", "UPDATE", f"WHEN (ROW({old}) IS DISTINCT FROM ROW({new})) "),
        )
        for name, event, when in events:
            mark = f"agent_card_{table}_{name}"
            if function == "agent_card_owners_changed()":
                yield (
                    f"{mark}_owner",
                    table,
                    f"CREATE TRIGGER {mark}_owner AFTER {event} ON {table} "
                    f"FOR EACH ROW {when}EXECUTE FUNCTION agent_card_owner_written()",
                )
            yield (
                mark,
                table,
                f"CREATE CONSTRAINT TRIGGER {mark} AFTER {event} ON {table} "
                f"{AT_COMMIT} {when}EXECUTE FUNCTION {function}",
            )


def upgrade() -> None:
    """Create the cards, their mark and the triggers that set it."""
    op.create_table(
        "agent_pick_cards",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("harness", sa.Text(), primary_key=True),
        sa.Column("card", JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column("agent_verdict_viewers", sa.Column("cards_version", sa.Uuid()))
    op.create_index(
        "ix_agent_verdict_viewers_cards",
        "agent_verdict_viewers",
        ["user_id"],
        postgresql_where=sa.text("cards_version IS NOT NULL"),
    )
    for statement in FUNCTIONS.values():
        # bounded: DDL only; defines a function and touches no rows.
        op.execute(statement)
    for _, _, statement in _triggers():
        # bounded: DDL only; defines a trigger and touches no rows.
        op.execute(statement)


def downgrade() -> None:
    """Drop the triggers, their functions, the mark and the cards."""
    for name, table, _ in _triggers():
        # bounded: DDL only; drops a trigger and touches no rows.
        op.execute(f"DROP TRIGGER {name} ON {table}")
    for function in reversed(FUNCTIONS):
        # bounded: DDL only; drops a function and touches no rows.
        op.execute(f"DROP FUNCTION {function}")
    op.drop_index("ix_agent_verdict_viewers_cards", table_name="agent_verdict_viewers")
    op.drop_column("agent_verdict_viewers", "cards_version")
    op.drop_table("agent_pick_cards")
