"""Re-key every stored round identity to one rule: the stored document without a list
of paths. A migration passes its own frozen paths, so a new rule never edits this."""

import hashlib
import json
import re
from typing import Any

import sqlalchemy as sa

Paths = tuple[tuple[str, ...], ...]
_NAME = re.compile(r"[a-z_]+")


def _stripped(column: str, paths: Paths, optional: tuple[str, ...] = ()) -> str:
    """SQL for the jsonb `column` without `paths`, one `#-` each, and without each
    `optional` key those leave as an empty object."""
    for name in (*(name for path in paths for name in path), *optional):
        if not _NAME.fullmatch(name):
            raise ValueError(f"not a document key: {name}")
    sql = "(" + column + "".join(f" #- '{{{','.join(path)}}}'" for path in paths) + ")"
    for key in optional:
        empty = f"{sql} -> '{key}' = '{{}}'::jsonb"
        sql = f"(CASE WHEN {empty} THEN {sql} - '{key}' ELSE {sql} END)"
    return sql


def _digest(identity: Any) -> str:
    """The digest `round_identity_digest` gives a document whose identity this is."""
    encoded = json.dumps(
        identity, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _rekey_trials(
    conn: sa.Connection, paths: Paths, optional: tuple[str, ...]
) -> dict[str, set[str]]:
    """Move each trial and its outcome to the digest of its own identity; returns the
    digests each old digest now holds, which is several only when a rule splits."""
    rows = conn.execute(
        sa.text(
            "SELECT DISTINCT evaluation_config_digest, "
            f"{_stripped('evaluation_config', paths, optional)} "
            "FROM trials WHERE evaluation_config_digest IS NOT NULL"
        )
    ).all()
    moves = [
        (source, json.dumps(identity), _digest(identity)) for source, identity in rows
    ]
    targets: dict[str, set[str]] = {}
    for source, _, target in moves:
        targets.setdefault(source, set()).add(target)
    # One UPDATE, so the score trigger fires once and each board is marked once.
    conn.execute(
        sa.text(
            "UPDATE trials t SET evaluation_config_digest = m.target "
            "FROM unnest(CAST(:sources AS text[]), CAST(:identities AS text[]), "
            "CAST(:targets AS text[])) AS m(source, identity, target) "
            "WHERE t.evaluation_config_digest = m.source AND m.source <> m.target "
            f"AND {_stripped('t.evaluation_config', paths, optional)} "
            "= CAST(m.identity AS jsonb)"
        ),
        {
            "sources": [source for source, _, _ in moves],
            "identities": [identity for _, identity, _ in moves],
            "targets": [target for _, _, target in moves],
        },
    )
    conn.execute(
        sa.text(
            "UPDATE trial_outcomes o "
            "SET evaluation_config_digest = t.evaluation_config_digest "
            "FROM trials t WHERE t.trial_id = o.trial_id "
            "AND o.evaluation_config_digest IS DISTINCT FROM t.evaluation_config_digest"
        )
    )
    # The flush below fires the flag trigger once per queued row, and the planner still
    # reads the queue as empty (2026-11-12: over an hour, 17 s once it is analysed).
    conn.execute(sa.text("ANALYZE score_refresh_queue"))
    # Flush the deferred guard, which blocks a later ALTER of `trials` in this chain.
    conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    return targets


def _rekey_rounds(conn: sa.Connection) -> None:
    """Move each completed round to its first member's digest; a later round landing
    on a taken position is dropped, and the worker's round sweep registers it again."""
    rows = conn.execute(
        sa.text(
            "SELECT r.round_id, r.dataset_id, r.config_digest, r.round_pool, "
            "r.round_number, t.evaluation_config_digest FROM completed_rounds r "
            "LEFT JOIN trials t ON t.trial_id = r.member_trial_ids[1] "
            "ORDER BY r.completed_at, r.round_id"
        )
    ).all()
    moves: dict[Any, tuple[tuple[Any, ...], tuple[Any, ...]]] = {}
    held: set[tuple[Any, ...]] = set()
    dropped: list[Any] = []
    for round_id, dataset_id, digest, pool, number, member_digest in rows:
        target = (dataset_id, member_digest or digest, pool, number)
        if target in {final for _, final in moves.values()}:
            dropped.append(round_id)
            continue
        moves[round_id] = ((dataset_id, digest, pool, number), target)
        held.add((dataset_id, digest, pool, number))
    # Review finding checked 2026-11-12 (a dropped round's analyses cascade away): of
    # production's 11 rounds none lands on a taken position under this rule, so none
    # is dropped; a rule that would drop one checks its analyses first, as #1329 did.
    conn.execute(
        sa.text("DELETE FROM completed_rounds WHERE round_id = ANY(:ids)"),
        {"ids": dropped},
    )
    pending = {rid: move for rid, move in moves.items() if move[0] != move[1]}
    # The position constraint is immediate, so a round moves only once the digest it
    # moves onto is free: a round another one moves away from goes after that one.
    while pending:
        ready = [rid for rid, (_, final) in pending.items() if final not in held]
        if not ready:
            raise RuntimeError("completed rounds hold each other's target digests")
        for round_id in ready:
            current, final = pending.pop(round_id)
            conn.execute(
                sa.text(
                    "UPDATE completed_rounds SET config_digest = :new "
                    "WHERE round_id = :id"
                ),
                {"new": final[1], "id": round_id},
            )
            held.discard(current)
            held.add(final)


def _rekey_campaigns(conn: sa.Connection, targets: dict[str, set[str]]) -> None:
    """Move each campaign's digest to the one it became; a digest that split takes the
    campaign's first finished tile's, the rule `campaign_cells` first set it by."""
    merged = {
        source: next(iter(held)) for source, held in targets.items() if len(held) == 1
    }
    conn.execute(
        sa.text(
            "UPDATE campaigns c SET config_digest = m.target "
            "FROM unnest(CAST(:sources AS text[]), CAST(:targets AS text[])) "
            "AS m(source, target) WHERE c.config_digest = m.source "
            "AND m.source <> m.target"
        ),
        {"sources": list(merged), "targets": list(merged.values())},
    )
    conn.execute(
        sa.text(
            "UPDATE campaigns c SET config_digest = f.digest FROM ("
            "SELECT DISTINCT ON (ct.campaign_id) ct.campaign_id, "
            "o.evaluation_config_digest AS digest FROM campaign_tasks ct "
            "JOIN trial_outcomes o ON o.trial_id = ct.trial_id "
            "WHERE ct.state = 'finished' AND o.evaluation_config_digest IS NOT NULL "
            "ORDER BY ct.campaign_id, ct.finished_at, ct.ordinal) f "
            "WHERE c.campaign_id = f.campaign_id "
            "AND c.config_digest = ANY(CAST(:split AS text[]))"
        ),
        {"split": [source for source, held in targets.items() if len(held) > 1]},
    )


def _rekey_efforts(conn: sa.Connection, targets: dict[str, set[str]]) -> None:
    """Carry each digest's observed effort levels to the digests it became, merged."""
    # One statement reads and removes, so a level a worker commits meanwhile is kept.
    rows = conn.execute(
        sa.text(
            "DELETE FROM configuration_observed_efforts "
            "RETURNING config_digest, efforts"
        )
    ).all()
    merged: dict[str, set[str]] = {}
    for digest, efforts in rows:
        for target in targets.get(digest, {digest}):
            merged.setdefault(target, set()).update(efforts)
    for digest, efforts in merged.items():
        conn.execute(
            sa.text(
                "INSERT INTO configuration_observed_efforts (config_digest, efforts) "
                "VALUES (:digest, CAST(:efforts AS text[]))"
            ),
            {"digest": digest, "efforts": sorted(efforts)},
        )


def rekey(conn: sa.Connection, paths: Paths, optional: tuple[str, ...] = ()) -> None:
    """Re-key trials, outcomes, completed rounds, campaigns and effort rows to the
    identity without `paths` and emptied `optional` keys; it merges or splits."""
    targets = _rekey_trials(conn, paths, optional)
    _rekey_rounds(conn)
    _rekey_campaigns(conn, targets)
    _rekey_efforts(conn, targets)
