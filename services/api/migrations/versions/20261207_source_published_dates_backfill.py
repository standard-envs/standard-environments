"""Backfill missing source publication dates and apply verified date corrections.

Fills dateless versions from siblings, then upstream sources, then 8 corrections.
"""

from __future__ import annotations

from alembic import op

revision = "c7d4e9a1f208"
down_revision = "3d4d76e7d34b"
branch_labels = None
depends_on = None

_FIRST_DATES = (
    ("abundant/swe-marathon", "2026-06-05"),
    ("agentdojo/agentdojo", "2024-06-18"),
    ("agentif/agentif", "2025-05-16"),
    ("aniriswu/officeeditbench", "2026-09-28"),
    ("biopharma-bench/biopharma-bench", "2026-09-22"),
    ("blobfishai/erpbench-100-suite", "2026-09-04"),
    ("cohere/terminal_bench_aai", "2025-03-20"),
    ("distdebug-bench/distdebug-bench", "2026-11-01"),
    ("drop/drop", "2019-03-01"),
    ("ec-swe/ec-swe", "2026-10-09"),
    ("featbench/featbench", "2025-09-26"),
    ("frontier-cs/frontier-cs-algorithm", "2026-02-07"),
    ("grandsmile/unicode", "2025-08-20"),
    ("harvey-labs/harvey-labs", "2026-09-18"),
    ("humaneval/humaneval", "2021-07-06"),
    ("hwe-bench-rtl/hwe-bench-rtl", "2026-11-11"),
    ("iclayout-bench/iclayout-bench", "2026-09-21"),
    ("jobbench/jobbench", "2026-05-25"),
    ("kc-bench/kc-bench", "2026-09-03"),
    ("longtail-swe/longtail-swe", "2026-11-06"),
    ("mgsm/mgsm", "2022-10-06"),
    ("mmlu/mmlu", "2020-09-07"),
    ("mmtb/multimedia-terminalbench", "2026-04-29"),
    ("openthoughts/openthoughts-tblite", "2026-02-20"),
    ("proximal-evals/frontier-swe-v2", "2026-09-21"),
    ("quesma/otel-bench", "2026-01-14"),
    ("repo2rlenv-pr-runtime/repo2rlenv-pr-runtime", "2026-05-27"),
    ("robocode/robocode", "2026-11-10"),
    ("rounakbende10/rh-swe-bench", "2026-05-18"),
    ("skill2env/skill2env", "2026-09-16"),
    ("strongreject/strongreject", "2024-02-10"),
    ("terminal-bench-pro/terminal-bench-pro", "2025-12-30"),
    ("thinkingbox-bench/thinkingbox-bench", "2026-04-22"),
    ("ucsb-nlp-chang/worldauditbench-threejs", "2026-09-27"),
)

_CORRECTIONS = (
    ("docmath-eval/docmath-eval", "2024-08-24", "2023-11-16"),
    ("dolphinbench/dolphinbench", "2026-09-22", "2026-09-21"),
    ("enigmaeval/enigmaeval", "2026-05-17", "2025-02-13"),
    ("rar-medicine/rar-medicine", "2026-02-23", "2025-07-23"),
    ("rar-science/rar-science", "2026-02-23", "2025-07-23"),
    ("skillcorpus-lifecycle/skillcorpus-lifecycle", "2026-10-23", "2026-08-31"),
    ("swtbench/swtbench", "2025-02-25", "2024-11-01"),
    ("terminal-bench-4/terminal-bench-4", "2026-08-26", "2026-07-23"),
)


def upgrade() -> None:
    """Propagate sibling dates, fill dateless upstreams, and apply 8 corrections."""
    # bounded: updates NULL rows in canonical_dataset_publications (~500 rows)
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = s.first_at "
        "FROM (SELECT name, min(source_published_at) AS first_at "
        "FROM canonical_dataset_publications "
        "WHERE source_published_at IS NOT NULL GROUP BY name) AS s "
        "WHERE p.name = s.name AND p.source_published_at IS NULL"
    )
    first_values = ", ".join(
        f"('{name}', TIMESTAMPTZ '{day} 00:00:00+00')" for name, day in _FIRST_DATES
    )
    # bounded: updates only NULL rows for the 34 named datasets in _FIRST_DATES
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = v.first_at "
        f"FROM (VALUES {first_values}) AS v(name, first_at) "
        "WHERE p.name = v.name AND p.source_published_at IS NULL"
    )
    correction_values = ", ".join(
        f"('{name}', DATE '{old_day}', TIMESTAMPTZ '{new_day} 00:00:00+00')"
        for name, old_day, new_day in _CORRECTIONS
    )
    # bounded: updates the 8 named datasets in _CORRECTIONS matching old_day/NULL
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = v.new_at "
        f"FROM (VALUES {correction_values}) AS v(name, old_day, new_at) "
        "WHERE p.name = v.name "
        "AND (p.source_published_at IS NULL "
        "OR (p.source_published_at AT TIME ZONE 'UTC')::date = v.old_day)"
    )


def downgrade() -> None:
    """Keep the dates: they are source facts, not schema state."""
