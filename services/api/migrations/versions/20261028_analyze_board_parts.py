"""Store each Analyze board as parts (`analyze_board_parts`), keyed by a new `board_id`
on every stored board row: the parts become the only copy of the document."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b6e2d8f4a1c3"
down_revision = "8d2f4a6c1e37"
branch_labels = None
depends_on = None

#: Every table whose rows store a board or a judge pairing.
BOARDS = (
    "analyze_group_stats",
    "analyze_judge_stats",
    "analyze_dataset_stats",
    "analyze_dataset_judge_stats",
)

#: Splits one table's documents as `analyze_parts.split` does, the correlation matrix
#: still as rows; the next refresh rewrites each part once, with digest keys; harmless.
SPLIT = """
WITH docs AS (SELECT board_id, document FROM {table}),
rows AS (
  SELECT d.board_id, c.value AS row, c.ordinality AS pos,
         jsonb_build_array('cells', c.value->>'config', c.value->>'task')::text AS part
    FROM docs d, jsonb_array_elements(coalesce(d.document->'cells', '[]'))
         WITH ORDINALITY c
  UNION ALL
  SELECT d.board_id, f.value, f.ordinality,
         jsonb_build_array('task_field', f.value->>'task')::text
    FROM docs d, jsonb_array_elements(coalesce(d.document->'task_field', '[]'))
         WITH ORDINALITY f
),
parts AS (
  SELECT board_id, part, jsonb_agg(row ORDER BY pos) AS content
    FROM rows GROUP BY board_id, part
  UNION ALL
  SELECT board_id, '["tasks"]', document->'tasks' FROM docs WHERE document ? 'tasks'
  UNION ALL
  SELECT board_id, '["stats", "task_corr"]', document->'stats'->'task_corr'
    FROM docs WHERE jsonb_typeof(document->'stats') = 'object'
     AND document->'stats' ? 'task_corr'
  UNION ALL
  SELECT board_id, '["board"]',
         CASE WHEN jsonb_typeof(rest->'stats') = 'object'
              THEN jsonb_set(rest, '{{stats}}', (rest->'stats') - 'task_corr')
              ELSE rest END
    FROM (
      SELECT board_id, document - 'tasks' - 'cells' - 'task_field'
             || CASE WHEN document ? 'cells' THEN '{{"cells": []}}'::jsonb
                     ELSE '{{}}' END
             || CASE WHEN document ? 'task_field' THEN '{{"task_field": []}}'::jsonb
                     ELSE '{{}}' END AS rest
        FROM docs
    ) r
)
INSERT INTO analyze_board_parts (board_id, part, digest, value)
SELECT board_id, part, md5(content::text), content FROM parts
"""

#: Rebuilds one table's documents from their parts, as `analyze_parts.assemble` does.
ASSEMBLE = """
WITH p AS (
  SELECT board_id, part, (part::jsonb)->>0 AS section, (part::jsonb)->>1 AS entry,
         value AS content
    FROM analyze_board_parts
),
lists AS (
  SELECT board_id, section, jsonb_agg(e ORDER BY part COLLATE "C", i) AS rows
    FROM p, jsonb_array_elements(content) WITH ORDINALITY x(e, i)
   WHERE section IN ('cells', 'task_field')
   GROUP BY board_id, section
),
docs AS (
  SELECT r.board_id,
         r.content
         || coalesce((SELECT jsonb_object_agg(l.section, l.rows) FROM lists l
                       WHERE l.board_id = r.board_id), '{{}}')
         || coalesce((SELECT jsonb_build_object('tasks', t.content) FROM p t
                       WHERE t.board_id = r.board_id AND t.section = 'tasks'), '{{}}')
         || coalesce((SELECT jsonb_build_object(
                                'stats', coalesce(r.content->'stats', '{{}}')
                                || jsonb_build_object('task_corr', {pairs}))
                        FROM p s WHERE s.board_id = r.board_id AND s.section = 'stats'
                         AND s.entry = 'task_corr'), '{{}}') AS document
    FROM p r WHERE r.section = 'board'
)
UPDATE {table} b SET document = docs.document FROM docs WHERE docs.board_id = b.board_id
"""

#: A stored correlation matrix (`s.content`) as the pair rows the older release reads.
PAIRS = """CASE WHEN jsonb_typeof(s.content) = 'object' THEN (
  SELECT coalesce(jsonb_agg(jsonb_build_object('a', a.v, 'b', b.v, 'r',
           s.content->'r'->(((a.i - 1) * jsonb_array_length(s.content->'tasks'))
                            + b.i - 1)::int) ORDER BY a.i, b.i), '[]')
    FROM jsonb_array_elements_text(s.content->'tasks') WITH ORDINALITY a(v, i),
         jsonb_array_elements_text(s.content->'tasks') WITH ORDINALITY b(v, i)
  ) ELSE s.content END"""

#: A board row's parts go with it, also when a benchmark or publication cascades.
DROP_PARTS = """
CREATE FUNCTION analyze_board_parts_drop() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM analyze_board_parts p USING gone WHERE p.board_id = gone.board_id;
  RETURN NULL;
END $$
"""


def upgrade() -> None:
    """Give every board row an id, split its document into parts, then drop it."""
    op.create_table(
        "analyze_board_parts",
        sa.Column("board_id", sa.Uuid(), nullable=False),
        sa.Column("part", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        # Not `content`: the Zero bootstrap contract refuses any published column so
        # named, the name of a transcript chunk's body.
        sa.Column("value", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("board_id", "part", name="pk_analyze_board_parts"),
    )
    op.execute(DROP_PARTS)
    for table in BOARDS:
        op.add_column(
            table,
            sa.Column(
                "board_id",
                sa.Uuid(),
                server_default=sa.text("gen_random_uuid()"),
                nullable=False,
            ),
        )
        op.create_unique_constraint(f"uq_{table}_board_id", table, ["board_id"])
        op.execute(SPLIT.format(table=table))
        op.drop_column(table, "document")
        op.execute(
            f"CREATE TRIGGER analyze_board_parts_drop AFTER DELETE ON {table} "
            "REFERENCING OLD TABLE AS gone FOR EACH STATEMENT "
            "EXECUTE FUNCTION analyze_board_parts_drop()"
        )


def downgrade() -> None:
    """Put each board's document back on its row from its parts, then drop the parts."""
    for table in BOARDS:
        op.execute(f"DROP TRIGGER analyze_board_parts_drop ON {table}")
        op.add_column(table, sa.Column("document", JSONB(), nullable=True))
        op.execute(ASSEMBLE.format(table=table, pairs=PAIRS))
        op.execute(f"UPDATE {table} SET document = '{{}}' WHERE document IS NULL")
        op.alter_column(table, "document", nullable=False)
        op.drop_constraint(f"uq_{table}_board_id", table, type_="unique")
        op.drop_column(table, "board_id")
    op.execute("DROP FUNCTION analyze_board_parts_drop()")
    op.drop_table("analyze_board_parts")
