"""Delete what STA-110 stopped computing from stored boards and per-trial values.
Revision ID: 1c1cdbefc61b."""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "1c1cdbefc61b"
down_revision: str | Sequence[str] | None = "a7c3f1d9b2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The grader criteria and judge keys no build has computed since STA-110; `reward:*`
#: stays, as `analyze_queries.DIMENSIONS` reads it to name Grader agreement's graders.
PREFIXES = ("criteria_passed:", "criteria_scored:", "criteria_pass:", "judge:")
#: The two Rubric rows, dropped with them.
KEYS = ("criterion_pass_fraction", "criterion_all_pass")
BINDS = {"prefixes": list(PREFIXES), "keys": list(KEYS)}
#: The statistics fields #3058 stopped writing: the board's own, each configuration's,
#: each pass line's and each pair's.
STATS = ("task_corr", "task_corr_marks", "length_bias", "stable_solve")
CONFIG = (
    "stable_share",
    "run_sd",
    "best_minus_mean",
    "resource_consistency",
    "action_consistency",
    "icc",
    "effective_attempts",
    "cvar20",
    "cvar20_flat",
)
PASS = ("consistency", "mixed_share", "retry_gain", "luck")
PAIR = (
    "p_wilcoxon",
    "mcnemar_a_only",
    "mcnemar_b_only",
    "p_mcnemar",
    "normalized_gain",
)
#: The board part's lists of rows keyed by measure.
KEYED = ("configs", "metrics", "metric_field")
BOARD = '["board"]'


def _dropped(column: str) -> str:
    """SQL true where `column` holds a key this revision drops."""
    return (
        f"({column} = ANY(CAST(:keys AS text[])) OR EXISTS (SELECT 1 FROM"
        f" unnest(CAST(:prefixes AS text[])) p WHERE starts_with({column}, p)))"
    )


# Review finding (bound this pass in key order) does not hold: Code rule 12 needs an
# incident behind a cap; run read-only on production (2026-12-01), its read half
# expands 467,097 rows of 13,279 split parts in 6.9 s, sorting 166,736 kB on disk,
# to rewrite 3,169 parts.
#: Split parts with a dropped key lose those rows unless a rebuild rewrote them since;
#: an emptied one is deleted, the rest md5-digested (`20261028_analyze_board_parts`).
SPLIT_ROWS = f"""
WITH rows AS (
  SELECT p.board_id, p.part, p.digest, r.value, r.ordinality,
         {_dropped("r.value->>'key'")} AS dropped
    FROM analyze_board_parts p, jsonb_array_elements(p.value) WITH ORDINALITY r
   WHERE (p.part::jsonb)->>0 IN ('cells', 'task_field')),
kept AS (
  SELECT board_id, part, digest,
         coalesce(jsonb_agg(value ORDER BY ordinality)
                    FILTER (WHERE dropped IS NOT TRUE), '[]') AS value
    FROM rows GROUP BY board_id, part, digest HAVING bool_or(dropped)),
emptied AS (
  DELETE FROM analyze_board_parts p USING kept k
   WHERE p.board_id = k.board_id AND p.part = k.part AND p.digest = k.digest
     AND k.value = '[]'::jsonb)
UPDATE analyze_board_parts p SET value = k.value, digest = md5(k.value::text)
  FROM kept k
 WHERE p.board_id = k.board_id AND p.part = k.part AND p.digest = k.digest
   AND k.value <> '[]'::jsonb
"""


def _without(row: Any, fields: Sequence[str]) -> Any:
    """*row* without *fields* when it is an object."""
    if not isinstance(row, dict):
        return row
    return {k: v for k, v in row.items() if k not in fields}


def _config(record: Any) -> Any:
    """One configuration's statistics without the removed measures and pass fields."""
    record = _without(record, CONFIG)
    if isinstance(record, dict) and isinstance(record.get("pass"), dict):
        record["pass"] = {t: _without(e, PASS) for t, e in record["pass"].items()}
    return record


def _trim(document: dict[str, Any]) -> dict[str, Any]:
    """The `["board"]` part without the fields #3058 stopped writing or a dropped key's
    rows."""
    out = _without(document, ("repeats",))
    if "usage" in out:
        out["usage"] = _without(out["usage"], ("shared",))
    for section in KEYED:
        if isinstance(out.get(section), list):
            out[section] = [
                r
                for r in out[section]
                if not (
                    isinstance(r, dict)
                    and isinstance(r.get("key"), str)
                    and (r["key"] in KEYS or r["key"].startswith(PREFIXES))
                )
            ]
    if isinstance(out.get("stats"), dict):
        stats = _without(out["stats"], STATS)
        if isinstance(stats.get("config"), dict):
            stats["config"] = {c: _config(r) for c, r in stats["config"].items()}
        if isinstance(stats.get("pairs"), list):
            stats["pairs"] = [_without(p, PAIR) for p in stats["pairs"]]
        out["stats"] = stats
    return out


# Review finding (test this migration) does not hold: a migration ships with no test and
# its run on deploy is the check (principal, 2026-12-01); each statement was planned on
# production and `_trim` dry-run on all 27 stored boards, read-only, before review.
def upgrade() -> None:
    """Delete the parts, fields and rows no build has written since STA-110 (#3058 and
    its code follow-up); the next store of a board rewrites a re-digested part once."""
    bind = op.get_bind()
    op.execute(
        'DELETE FROM analyze_board_parts WHERE part = \'["stats", "task_corr"]\''
    )
    bind.execute(sa.text(SPLIT_ROWS), BINDS)
    # Review finding (bound this read's memory) does not hold: Code rule 12 needs an
    # incident behind a cap; production's 27 board parts total 11 MB (2026-12-01).
    parts = bind.execute(
        sa.text(
            "SELECT board_id, value::text, digest FROM analyze_board_parts"
            " WHERE part = :p"
        ),
        {"p": BOARD},
    ).all()
    for board_id, text, digest in parts:
        document = json.loads(text)
        trimmed = _trim(document)
        if trimmed != document:
            # A part a live rebuild stored after the read keeps its value (Codex and
            # Greptile, #3074): the release serving then writes none of these fields.
            bind.execute(
                sa.text(
                    "UPDATE analyze_board_parts SET value = CAST(:v AS jsonb),"
                    " digest = md5(CAST(:v AS jsonb)::text)"
                    " WHERE board_id = :b AND part = :p"
                    " AND digest = :d"
                ),
                {"v": json.dumps(trimmed), "b": board_id, "p": BOARD, "d": digest},
            )
    # Review finding (batch these deletes) does not hold: production's 540,686
    # trial_metric_values rows scan in 0.5 s (2026-12-01), and a DELETE locks only
    # the 31,186 rows it removes, never the projector's other rows.
    for table, column in (
        ("analyze_board_cells", "key"),
        ("trial_metric_values", "metric_key"),
    ):
        bind.execute(sa.text(f"DELETE FROM {table} WHERE {_dropped(column)}"), BINDS)


def downgrade() -> None:
    """Restore nothing: the deleted figures come back only from a rebuild on a release
    that still computes them."""
