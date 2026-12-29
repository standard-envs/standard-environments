"""Add release-date provenance columns, backfill 32 NULL benchmarks, fix TB 4.1.0."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "a9e4c2d17b03"
down_revision: str = "5d2c8e7f1a94"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_TABLES = ("canonical_dataset_publications", "dataset_pipeline_runs")
_KIND_CHECK = (
    "source_published_at_kind IS NULL OR source_published_at_kind IN ("
    "'manual_verified','paper_publication','upstream_release',"
    "'upstream_repo_created','harbor_hub_fallback')"
)
_SOURCE_COHERENT_CHECK = (
    "(source_published_at IS NOT NULL OR "
    "(source_published_at_kind IS NULL AND source_published_at_source IS NULL)) "
    "AND (source_published_at_source IS NULL OR "
    "(source_published_at_kind IS NOT NULL AND "
    "(source_published_at_source LIKE 'https://%' "
    "OR source_published_at_source LIKE 'urn:%')))"
)

#: Verified dates for the 32 NULL-date public benchmarks (21 GH/HF, 11 Hub fallback).
_BACKFILL_DATES: tuple[tuple[str, str, str, str], ...] = (
    (
        "abundant/swe-gen-cpp",
        "2026-02-20 19:52:51+00",
        "https://github.com/abundant-ai/SWE-gen-Cpp",
        "upstream_repo_created",
    ),
    (
        "abundant/swe-gen-go",
        "2026-02-20 19:24:44+00",
        "https://github.com/abundant-ai/SWE-gen-Go",
        "upstream_repo_created",
    ),
    (
        "abundant/swe-gen-java",
        "2026-02-05 02:08:26+00",
        "https://github.com/abundant-ai/SWE-gen-Java",
        "upstream_repo_created",
    ),
    (
        "abundant/swe-gen-js",
        "2026-01-15 08:54:12+00",
        "https://github.com/abundant-ai/SWE-gen-JS",
        "upstream_repo_created",
    ),
    (
        "abundant/swe-gen-rust",
        "2026-02-20 08:39:12+00",
        "https://github.com/abundant-ai/SWE-gen-Rust",
        "upstream_repo_created",
    ),
    (
        "ai-forever/harness-bench-fast",
        "2026-05-23 09:07:04+00",
        "https://github.com/ai-forever/harness-bench-fast",
        "upstream_repo_created",
    ),
    (
        "blobfishai/arc-crm-6",
        "2026-09-05 03:09:18+00",
        "https://github.com/blobfishai/arc-crm-agent-simulation",
        "upstream_repo_created",
    ),
    (
        "blobfishai/counselbench-100",
        "2026-08-25 23:16:06+00",
        "https://huggingface.co/datasets/SamuelChien821/counselbench-100",
        "upstream_repo_created",
    ),
    (
        "blobfishai/dealbench-100-suite",
        "2026-09-01 18:17:44+00",
        "https://huggingface.co/datasets/SamuelChien821/dealbench-100",
        "upstream_repo_created",
    ),
    (
        "blobfishai/devopsbench-100",
        "2026-08-26 21:42:34+00",
        "https://huggingface.co/datasets/SamuelChien821/devopsbench-100",
        "upstream_repo_created",
    ),
    (
        "blobfishai/domainbench-24",
        "2026-08-26 19:58:45+00",
        "https://huggingface.co/datasets/SamuelChien821/blobfish-domainbench-24",
        "upstream_repo_created",
    ),
    (
        "blobfishai/factorybench-100",
        "2026-08-27 07:30:08+00",
        "https://github.com/blobfishai/factory-agent-simulation",
        "upstream_repo_created",
    ),
    (
        "blobfishai/hubbench",
        "2026-09-02 03:55:45+00",
        "https://huggingface.co/datasets/SamuelChien821/hubbench",
        "upstream_repo_created",
    ),
    (
        "blobfishai/ledgerbench-100",
        "2026-08-26 22:06:32+00",
        "https://huggingface.co/datasets/SamuelChien821/ledgerbench-100",
        "upstream_repo_created",
    ),
    (
        "blobfishai/salesbench-100",
        "2026-08-26 18:57:19+00",
        "https://github.com/blobfishai/sales-agent-simulation",
        "upstream_repo_created",
    ),
    (
        "blobfishai/semikongbench-100",
        "2026-09-02 21:49:01+00",
        "https://huggingface.co/datasets/SamuelChien821/semikongbench-100",
        "upstream_repo_created",
    ),
    (
        "factory-ai/legacy-bench",
        "2026-04-02 16:13:54+00",
        "https://github.com/Factory-AI/legacy-bench",
        "upstream_repo_created",
    ),
    (
        "frontier-rsi/frontier-rsi",
        "2026-11-18 10:25:58+00",
        "https://github.com/abundant-ai/frontier-rsi",
        "upstream_repo_created",
    ),
    (
        "gnucleus-ai/cad-bench",
        "2026-05-13 21:21:06+00",
        "https://github.com/gNucleus-AI/cad-bench-submission",
        "upstream_repo_created",
    ),
    (
        "svgap/svgap-reset-release",
        "2026-07-03 02:53:26+00",
        "https://github.com/shraddhasridhar/svgap",
        "upstream_repo_created",
    ),
    (
        "tinycomputerai/bun-server-bench",
        "2026-06-15 21:33:47+00",
        "https://github.com/tinycomputerai/bun-server-bench",
        "upstream_repo_created",
    ),
    (
        "aarr/aarri-bench",
        "2026-05-31 00:00:00+00",
        "https://hub.harborframework.com/orgs/aarr/datasets/aarri-bench/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "blobfishai/webbench",
        "2026-09-18 00:00:00+00",
        "https://hub.harborframework.com/orgs/blobfishai/datasets/webbench/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "datacurve/deep-swe-1-1",
        "2026-08-06 00:00:00+00",
        "https://hub.harborframework.com/orgs/datacurve/datasets/deep-swe-1-1/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "libragent-media-desktop-10/libragent-media-desktop-10",
        "2026-09-19 00:00:00+00",
        "https://hub.harborframework.com/orgs/fritzprix/datasets/libragent-media-desktop-10/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "nvats/codeskills-bench",
        "2026-04-18 00:00:00+00",
        "https://hub.harborframework.com/orgs/nvats/datasets/codeskills-bench/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "polyvorlabs/cyberdefense-bench",
        "2026-08-13 00:00:00+00",
        "https://hub.harborframework.com/orgs/polyvorlabs/datasets/cyberdefense-bench/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "reasoning-gym/reasoning-gym-hard",
        "2026-03-24 00:00:00+00",
        "https://hub.harborframework.com/orgs/reasoning-gym/datasets/reasoning-gym-hard/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "red-hat-ai/haiku-hard",
        "2026-08-03 00:00:00+00",
        "https://hub.harborframework.com/orgs/red-hat-ai/datasets/haiku-hard/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "red-hat-ai/SWE-benchify-hard",
        "2026-08-06 00:00:00+00",
        "https://hub.harborframework.com/orgs/red-hat-ai/datasets/SWE-benchify-hard/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "swe-rebench-v2-1-rl/swe-rebench-v2-1-rl",
        "2026-11-05 00:00:00+00",
        "https://hub.harborframework.com/orgs/ibragim-badertdinov/datasets/swe-rebench-v2.1-rl/latest/versions",
        "harbor_hub_fallback",
    ),
    (
        "thetalab/vector-edit-gym",
        "2026-05-25 00:00:00+00",
        "https://hub.harborframework.com/orgs/thetalab/datasets/vector-edit-gym/latest/versions",
        "harbor_hub_fallback",
    ),
)

_TB41_CORRECTION = (
    "terminal-bench-4/terminal-bench-4",
    "1.2.0",
    "2026-07-23",
    "2026-11-03 20:39:05+00",
    "https://github.com/harbor-framework/terminal-bench/releases/tag/v4.1.0",
    "upstream_release",
)


def upgrade() -> None:
    """Add provenance columns, backfill 32 NULL benchmarks, and fix TB 4.1.0 date."""
    # bounded: stop waiting if acquiring a table lock takes over 2 seconds.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in _TABLES:
        op.add_column(
            table, sa.Column("source_published_at_source", sa.Text(), nullable=True)
        )
        op.add_column(
            table, sa.Column("source_published_at_kind", sa.Text(), nullable=True)
        )
        op.create_check_constraint("published_at_kind_closed", table, _KIND_CHECK)
        op.create_check_constraint(
            "published_at_source_coherent", table, _SOURCE_COHERENT_CHECK
        )

    values = ", ".join(
        f"('{name}', TIMESTAMPTZ '{ts}', '{source}', '{kind}')"
        for name, ts, source, kind in _BACKFILL_DATES
    )
    # bounded: fills only NULL source_published_at rows for 32 benchmarks (~63 rows).
    op.execute(
        "UPDATE canonical_dataset_publications AS p "
        "SET source_published_at = v.published_at, "
        "source_published_at_source = v.published_at_source, "
        "source_published_at_kind = v.published_at_kind "
        f"FROM (VALUES {values}) AS "
        "v(name, published_at, published_at_source, published_at_kind) "
        "WHERE p.name = v.name AND p.source_published_at IS NULL"
    )

    tb_name, tb_version, tb_old_day, tb_ts, tb_source, tb_kind = _TB41_CORRECTION
    # bounded: updates 1 named row (terminal-bench-4 v1.2.0) when NULL or 2026-07-23.
    op.execute(
        "UPDATE canonical_dataset_publications "
        f"SET source_published_at = TIMESTAMPTZ '{tb_ts}', "
        f"source_published_at_source = '{tb_source}', "
        f"source_published_at_kind = '{tb_kind}' "
        f"WHERE name = '{tb_name}' AND version = '{tb_version}' "
        "AND (source_published_at IS NULL "
        f"OR (source_published_at AT TIME ZONE 'UTC')::date = DATE '{tb_old_day}')"
    )


def downgrade() -> None:
    """Drop provenance columns and constraints while keeping source dates intact."""
    # bounded: use the same transaction-local lock timeout on downgrade.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in reversed(_TABLES):
        op.drop_constraint("published_at_source_coherent", table, type_="check")
        op.drop_constraint("published_at_kind_closed", table, type_="check")
        op.drop_column(table, "source_published_at_kind")
        op.drop_column(table, "source_published_at_source")
