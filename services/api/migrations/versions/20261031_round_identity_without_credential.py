"""Key rounds on what ran: the credential route leaves the configuration digest."""

import hashlib
import json
from pathlib import Path
from runpy import run_path
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "b8e4f1a7c3d6"
down_revision = "8f2c6a1d9b43"
branch_labels = None
depends_on = None


def _follow_trials(conn: sa.Connection) -> None:
    """Bring outcomes to their trial's digest, since readers use both before the queued
    projection runs. Flush the deferred guard, which blocks a chained ALTER of `trials`.
    """
    conn.execute(
        sa.text(
            "UPDATE trial_outcomes o "
            "SET evaluation_config_digest = t.evaluation_config_digest "
            "FROM trials t WHERE t.trial_id = o.trial_id "
            "AND o.evaluation_config_digest IS DISTINCT FROM t.evaluation_config_digest"
        )
    )
    conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))


def _digest(document: dict[str, Any], *, with_route: bool) -> str:
    """Frozen copy of the digest rule: the round identity, or the old one with its
    credential route."""
    left_out = {"judge"} if with_route else {"judge", "credential_source"}
    identity = {key: value for key, value in document.items() if key not in left_out}
    encoded = json.dumps(
        identity, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _rekey_rounds(conn: sa.Connection, target_of: dict[Any, str]) -> None:
    """Move each completed round to its target digest by the judge migration's rule."""
    # Review finding (a dropped round's analyses cascade away) checked 2026-10-31: of
    # production's 8 rounds, 1 is in a merged setup, with no analyses, and its other
    # route has 6 jobs for 147 tasks. Moving a report to the kept round would credit
    # it with trials it never read: `membership_digest` names the trials it read.
    earlier = run_path(
        str(Path(__file__).with_name("20261008_round_identity_without_judge.py"))
    )
    earlier["_rekey_rounds"](conn, target_of)


def _configurations(conn: sa.Connection) -> list[Any]:
    """Each stored digest with every document stored under it."""
    return list(
        conn.execute(
            sa.text(
                "SELECT DISTINCT evaluation_config_digest, evaluation_config "
                "FROM trials WHERE evaluation_config_digest IS NOT NULL"
            )
        ).all()
    )


def upgrade() -> None:
    """Re-key every trial, outcome and completed round without the route; one UPDATE
    fires the score trigger once, so the worker's start-up pass marks each board once.
    """
    conn = op.get_bind()
    digest_of = {
        digest: _digest(document, with_route=False)
        for digest, document in _configurations(conn)
    }
    conn.execute(
        sa.text(
            "UPDATE trials t SET evaluation_config_digest = m.target "
            "FROM unnest(CAST(:sources AS text[]), CAST(:targets AS text[])) "
            "AS m(source, target) WHERE t.evaluation_config_digest = m.source"
        ),
        {"sources": list(digest_of), "targets": list(digest_of.values())},
    )
    _follow_trials(conn)
    rounds = conn.execute(
        sa.text("SELECT round_id, config_digest FROM completed_rounds")
    ).all()
    _rekey_rounds(
        conn,
        {
            round_id: digest_of[digest]
            for round_id, digest in rounds
            if digest in digest_of
        },
    )


def downgrade() -> None:
    """Restore the digests that keep the route; a round takes its first member's."""
    conn = op.get_bind()
    restored = {
        (digest, document["credential_source"]): _digest(document, with_route=True)
        for digest, document in _configurations(conn)
    }
    conn.execute(
        sa.text(
            "UPDATE trials t SET evaluation_config_digest = m.target "
            "FROM unnest(CAST(:sources AS text[]), CAST(:routes AS text[]), "
            "CAST(:targets AS text[])) AS m(source, route, target) "
            "WHERE t.evaluation_config_digest = m.source "
            "AND t.evaluation_config->>'credential_source' = m.route"
        ),
        {
            "sources": [source for source, _ in restored],
            "routes": [route for _, route in restored],
            "targets": list(restored.values()),
        },
    )
    _follow_trials(conn)
    rounds = conn.execute(
        sa.text(
            "SELECT r.round_id, t.evaluation_config_digest FROM completed_rounds r "
            "JOIN trials t ON t.trial_id = r.member_trial_ids[1]"
        )
    ).all()
    _rekey_rounds(conn, dict(rounds))
