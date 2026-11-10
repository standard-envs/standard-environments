"""Give job_serving_providers' checks the names its model declares.

20261107 passed full names through the `ck_%(table_name)s_` convention, so each was
prefixed twice."""

from alembic import op

revision = "d7a2e9c41b58"
down_revision = "c71e4a9d2b58"
branch_labels = None
depends_on = None

#: Each check's doubled, truncated name from 20261107, and the name its model declares.
RENAMES = (
    (
        "ck_job_serving_providers_ck_job_serving_providers_calls_d33a",
        "ck_job_serving_providers_calls_non_negative",
    ),
    (
        "ck_job_serving_providers_ck_job_serving_providers_promp_c245",
        "ck_job_serving_providers_prompt_tokens_non_negative",
    ),
    (
        "ck_job_serving_providers_ck_job_serving_providers_cache_105c",
        "ck_job_serving_providers_cached_tokens_non_negative",
    ),
    (
        "ck_job_serving_providers_ck_job_serving_providers_cache_2331",
        "ck_job_serving_providers_cache_write_tokens_non_negative",
    ),
    (
        "ck_job_serving_providers_ck_job_serving_providers_model_76d0",
        "ck_job_serving_providers_model_nonempty",
    ),
    (
        "ck_job_serving_providers_ck_job_serving_providers_provi_59e5",
        "ck_job_serving_providers_provider_nonempty",
    ),
)


def upgrade() -> None:
    """Rename each check; only the catalog changes, no row is read."""
    for old, new in RENAMES:
        op.execute(
            f"ALTER TABLE job_serving_providers RENAME CONSTRAINT {old} TO {new}"
        )


def downgrade() -> None:
    """Put the doubled names back."""
    for old, new in RENAMES:
        op.execute(
            f"ALTER TABLE job_serving_providers RENAME CONSTRAINT {new} TO {old}"
        )
