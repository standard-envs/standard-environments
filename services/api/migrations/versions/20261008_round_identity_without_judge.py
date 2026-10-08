"""Key rounds on the model details only: the judge leaves the configuration digest."""

import hashlib
import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "a7d2c9e4b1f3"
down_revision = "c4e1d8a2f6b9"
branch_labels = None
depends_on = None


def _digest(document: dict[str, Any], *, with_judge: bool) -> str:
    """Frozen copy of the digest rule: the round identity, or the old whole document."""
    identity = (
        document
        if with_judge
        else {key: value for key, value in document.items() if key != "judge"}
    )
    encoded = json.dumps(
        identity, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _rekey_rounds(conn: sa.Connection, target_of: dict[Any, str]) -> None:
    """Move each completed round (by id) to its target digest; a later round landing
    on a taken position is dropped, and the worker's round sweep registers it again."""
    rows = conn.execute(
        sa.text(
            "SELECT round_id, dataset_id, config_digest, round_pool, round_number "
            "FROM completed_rounds ORDER BY completed_at, round_id"
        )
    ).all()
    taken: set[tuple[Any, str, str, int]] = set()
    for round_id, dataset_id, digest, pool, number in rows:
        target = target_of.get(round_id, digest)
        position = (dataset_id, target, pool, number)
        if position in taken:
            conn.execute(
                sa.text("DELETE FROM completed_rounds WHERE round_id = :id"),
                {"id": round_id},
            )
            continue
        taken.add(position)
        if target != digest:
            conn.execute(
                sa.text(
                    "UPDATE completed_rounds SET config_digest = :new "
                    "WHERE round_id = :id"
                ),
                {"new": target, "id": round_id},
            )


def upgrade() -> None:
    """Re-key every trial's digest and every completed round without the judge."""
    conn = op.get_bind()
    configs = conn.execute(
        sa.text(
            "SELECT DISTINCT evaluation_config_digest, evaluation_config FROM trials "
            "WHERE evaluation_config_digest IS NOT NULL"
        )
    ).all()
    digest_of: dict[str, str] = {}
    for old, document in configs:
        new = _digest(document, with_judge=False)
        digest_of[old] = new
        conn.execute(
            sa.text(
                "UPDATE trials SET evaluation_config_digest = :new "
                "WHERE evaluation_config_digest = :old"
            ),
            {"new": new, "old": old},
        )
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
    """Restore the whole-document digests; a round takes its first member's digest."""
    conn = op.get_bind()
    configs = conn.execute(
        sa.text(
            "SELECT DISTINCT evaluation_config_digest, evaluation_config FROM trials "
            "WHERE evaluation_config_digest IS NOT NULL"
        )
    ).all()
    for new, document in configs:
        conn.execute(
            sa.text(
                "UPDATE trials SET evaluation_config_digest = :old "
                "WHERE evaluation_config_digest = :new "
                "AND evaluation_config = CAST(:document AS jsonb)"
            ),
            {
                "old": _digest(document, with_judge=True),
                "new": new,
                "document": json.dumps(document),
            },
        )
    restored = conn.execute(
        sa.text(
            "SELECT r.round_id, t.evaluation_config_digest FROM completed_rounds r "
            "JOIN trials t ON t.trial_id = r.member_trial_ids[1]"
        )
    ).all()
    _rekey_rounds(conn, dict(restored))
