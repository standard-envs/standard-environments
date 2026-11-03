"""Backfill upstream first-publication dates for datasets admitted with a waived date.

Each date is the upstream's first public appearance: the Hugging Face dataset's
creation, else the GitHub repository's creation, else the paper's first arXiv
version. A publication that lacks a date first takes the earliest date recorded
on another version of the same dataset.
"""

from alembic import op

revision = "5d1c0e7a9b42"
down_revision = "453d5f70e2e0"
branch_labels = None
depends_on = None

_FIRST_DATES = (
    ("MathArena/aime_2026", "2026-02-13"),
    ("aacr-bench/aacr-bench", "2026-02-02"),
    ("aider-polyglot/aider-polyglot", "2024-12-22"),
    ("ale/ale", "2026-05-04"),
    ("algotune/algotune", "2025-07-02"),
    ("ampermbench/ampermbench", "2026-04-04"),
    ("apex-agents/apex-agents", "2026-01-14"),
    ("apexintelligence-ai/asi-bench-seed31415-b1", "2026-07-28"),
    ("apexintelligence-ai/asi-bench-seed31415-b2", "2026-07-28"),
    ("apexintelligence-ai/asi-bench-seed31415-b3", "2026-07-28"),
    ("apexintelligence-ai/asi-bench-seed31415-b4", "2026-07-28"),
    ("aspi/aspi", "2026-05-13"),
    ("authorizationbench/authorizationbench", "2026-10-20"),
    ("benchflow/skillsbench", "2026-05-05"),
    ("clashbench/clashbench", "2026-09-15"),
    ("claw-swe-bench/claw-swe-bench", "2026-06-10"),
    ("clbench/clbench", "2026-01-26"),
    ("continualskillbench/continualskillbench", "2026-08-04"),
    ("dabstep/dabstep", "2024-12-21"),
    ("dacode/dacode", "2024-05-29"),
    ("dataworld-bench/dataworld-bench", "2026-10-13"),
    ("delta-tau-bench/delta-tau-bench", "2026-10-25"),
    ("dmaic-bench/dmaic-bench", "2026-10-22"),
    ("dolphinbench/dolphinbench", "2026-09-22"),
    ("duma-benchmark/duma-benchmark", "2025-10-30"),
    ("facebook/BigOBench", "2025-03-14"),
    ("gameasg-bench/gameasg-bench", "2026-09-17"),
    ("google/simpleqa-verified", "2025-09-22"),
    ("healthbench/healthbench", "2025-08-27"),
    ("hera-bench/hera-bench", "2026-10-16"),
    ("hil-bench/hil-bench", "2026-03-27"),
    ("ineqmath/ineqmath", "2025-05-15"),
    ("infuse/infuse", "2026-10-14"),
    ("lab-bench/lab-bench", "2024-07-13"),
    ("lakera/b3-agent-security-benchmark-weak", "2025-11-04"),
    ("lawbench/lawbench", "2023-09-01"),
    ("legalbench/legalbench", "2023-03-16"),
    ("metrollm-bench/metrollm-bench", "2026-06-19"),
    ("metrollm-bench/metrollm-bench-tier1-heldout", "2026-06-19"),
    ("mimo-v2.6-rl-harbor-code/mimo-v2.6-rl-harbor-code", "2026-09-26"),
    ("mimo-v2.6-rl-harbor-general/mimo-v2.6-rl-harbor-general", "2026-09-26"),
    ("mimo-v2.6-rl-harbor-music/mimo-v2.6-rl-harbor-music", "2026-09-26"),
    ("mimo-v2.6-rl-harbor-terminal/mimo-v2.6-rl-harbor-terminal", "2026-09-26"),
    ("mimo-v2.6-rl-harbor-webdev/mimo-v2.6-rl-harbor-webdev", "2026-09-26"),
    ("mlops-bench/mlops-bench", "2026-09-30"),
    ("nvidia/cvdp_benchmark", "2025-06-18"),
    ("openai/frontierscience", "2025-12-15"),
    ("pinchbench/pinchbench", "2026-02-11"),
    ("repo2rlenv-cli-gym/repo2rlenv-cli-gym", "2026-09-14"),
    ("repo2rlenv-code-instruct/repo2rlenv-code-instruct", "2026-07-21"),
    ("repo2rlenv-commit-runtime/repo2rlenv-commit-runtime", "2026-06-16"),
    ("repo2rlenv-cve-patches/repo2rlenv-cve-patches", "2026-06-18"),
    ("repo2rlenv-dataarc/repo2rlenv-dataarc", "2026-09-14"),
    ("repo2rlenv-endless-terminals/repo2rlenv-endless-terminals", "2026-09-14"),
    ("repo2rlenv-equivalence-tests/repo2rlenv-equivalence-tests", "2026-07-22"),
    ("repo2rlenv-r2e-gym/repo2rlenv-r2e-gym", "2026-09-14"),
    ("repo2rlenv-r2e/repo2rlenv-r2e", "2026-09-14"),
    ("repo2rlenv-scaler/repo2rlenv-scaler", "2026-09-14"),
    ("repo2rlenv-swe-flow/repo2rlenv-swe-flow", "2026-09-14"),
    ("repo2rlenv-swe-gen/repo2rlenv-swe-gen", "2026-09-14"),
    ("repo2rlenv-swe-next/repo2rlenv-swe-next", "2026-09-14"),
    ("repo2rlenv-swe-smith/repo2rlenv-swe-smith", "2026-09-14"),
    ("repo2rlenv-terminalworld/repo2rlenv-terminalworld", "2026-09-14"),
    ("repo2rlenv-tmax/repo2rlenv-tmax", "2026-09-14"),
    ("rli/rli", "2025-11-01"),
    ("rubricbench/rubricbench", "2026-03-01"),
    ("sabench/sabench", "2026-10-25"),
    ("scaleai/drugdiscoverybench", "2026-06-26"),
    ("skillcorpus-lifecycle/skillcorpus-lifecycle", "2026-10-23"),
    ("sldbench/sldbench", "2025-07-27"),
    ("smoldataenvs-harbor-eval/smoldataenvs-harbor-eval", "2026-09-24"),
    ("smoldataenvs-harbor-test/smoldataenvs-harbor-test", "2026-09-24"),
    ("spreadsheetbench-verified/spreadsheetbench-verified", "2025-08-04"),
    ("sunblaze-ucb/cybergym", "2025-05-14"),
    ("swe-prometheus/swe-prometheus", "2026-09-08"),
    ("swe-residual/swe-residual", "2026-10-19"),
    ("swebench-multilingual/swebench-multilingual", "2025-04-29"),
    ("swesmith/swesmith", "2025-05-01"),
    ("swtbench/swtbench", "2025-02-25"),
    ("tau-indian-banking/tau-indian-banking", "2026-08-31"),
    ("wildawm/wildawm", "2026-10-18"),
)


def upgrade() -> None:
    """Fill missing dates from sibling versions, then from the upstream source."""
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = s.first_at "
        "FROM (SELECT name, min(source_published_at) AS first_at "
        "FROM canonical_dataset_publications "
        "WHERE source_published_at IS NOT NULL GROUP BY name) AS s "
        "WHERE p.name = s.name AND p.source_published_at IS NULL"
    )
    values = ", ".join(
        f"('{name}', TIMESTAMPTZ '{day} 00:00:00+00')" for name, day in _FIRST_DATES
    )
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = v.first_at "
        f"FROM (VALUES {values}) AS v(name, first_at) "
        "WHERE p.name = v.name AND p.source_published_at IS NULL"
    )


def downgrade() -> None:
    """Keep the dates: they are source facts, not schema state."""
