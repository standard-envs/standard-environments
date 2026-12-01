"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import sqlalchemy as sa

PARENT = "76fd0b31c29e"
REVISION = "b6d2f8a4c1e7"
#: The checks rollback restores, each as (table, constraint name).
RESTORED = (
    ("endpoint_models", "ck_endpoint_models_model_id_bounded"),
    ("endpoint_models", "ck_endpoint_models_default_reasoning_effort_bounded"),
    ("endpoint_models", "ck_endpoint_models_reasoning_style_bounded"),
    ("endpoint_models", "ck_endpoint_models_sampling_reasoning_bounded"),
    ("endpoint_models", "ck_endpoint_models_declared_quantization_bounded"),
    ("endpoint_models", "ck_endpoint_models_load_settings_bounded"),
    ("user_cli_models", "ck_user_cli_models_harness_bounded"),
    ("job_gateway_routes", "ck_job_gateway_routes_model_quantization_bounded"),
    ("job_gateway_routes", "ck_job_gateway_routes_judge_model_quantization_bounded"),
    (
        "job_gateway_routes",
        "ck_job_gateway_routes_model_default_reasoning_effort_bounded",
    ),
    ("job_gateway_routes", "ck_job_gateway_routes_sampling_reasoning_bounded"),
    ("job_gateway_routes", "ck_job_gateway_routes_model_load_settings_bounded"),
)
#: The checks the upgrade leaves, each as (table, constraint name).
NEW = (
    ("endpoint_models", "ck_endpoint_models_model_id_bounded"),
    ("endpoint_models", "ck_endpoint_models_default_reasoning_effort_not_empty"),
    ("endpoint_models", "ck_endpoint_models_reasoning_style_not_empty"),
    ("endpoint_models", "ck_endpoint_models_sampling_reasoning_not_empty"),
    ("endpoint_models", "ck_endpoint_models_declared_quantization_not_empty"),
    ("endpoint_models", "ck_endpoint_models_load_settings_not_empty"),
    ("user_cli_models", "ck_user_cli_models_harness_not_empty"),
    ("job_gateway_routes", "ck_job_gateway_routes_model_quantization_not_empty"),
    ("job_gateway_routes", "ck_job_gateway_routes_judge_model_quantization_not_empty"),
    (
        "job_gateway_routes",
        "ck_job_gateway_routes_model_default_reasoning_effort_not_empty",
    ),
    ("job_gateway_routes", "ck_job_gateway_routes_sampling_reasoning_not_empty"),
    ("job_gateway_routes", "ck_job_gateway_routes_model_load_settings_valid"),
)


def _engine(url: str) -> sa.engine.Engine:
    """A sync engine on the temporary database."""
    return sa.create_engine(url.replace("+asyncpg", "+psycopg"))
