"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa

from ge_api.db.tables import ModelEndpoint, User
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
)
from ge_core.ports.identity import Role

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


def _check(engine: sa.engine.Engine, table: str, name: str) -> tuple[str, bool] | None:
    """A check's definition and `convalidated` flag, or None when it is absent."""
    with engine.begin() as connection:
        row = connection.execute(
            sa.text(
                "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint "
                "WHERE conname = :name AND conrelid = CAST(:table AS regclass)"
            ),
            {"name": name, "table": table},
        ).first()
    return None if row is None else (row[0], row[1])


def _model(endpoint_id: object, model_id: str, **fields: object) -> sa.Insert:
    """An `endpoint_models` insert of *model_id* with the given extra *fields*, naming
    only these columns so it runs at any revision, before later columns exist."""
    values = {
        "endpoint_id": endpoint_id,
        "model_id": model_id,
        "display_name": "model",
        "gateway_alias": f"sh-{str(endpoint_id)[:8]}-{uuid4().hex[:12]}",
        "seen_at": datetime.now(UTC),
        **fields,
    }
    table = sa.table("endpoint_models", *(sa.column(name) for name in values))
    return sa.insert(table).values(**values)


def _endpoint(engine: sa.engine.Engine) -> object:
    """Store an owner and one endpoint; return the endpoint id."""
    endpoint_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.insert(User).values(
                user_id="length-owner", role=Role.CONTRIBUTOR, display_name="owner"
            )
        )
        connection.execute(
            sa.insert(ModelEndpoint).values(
                endpoint_id=endpoint_id,
                user_id="length-owner",
                label="studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.test",
                status=EndpointStatus.CONNECTED,
            )
        )
    return endpoint_id


def _engine(url: str) -> sa.engine.Engine:
    """A sync engine on the temporary database."""
    return sa.create_engine(url.replace("+asyncpg", "+psycopg"))


def _store_a_route(engine: sa.engine.Engine, long_text: str) -> None:
    """A job route copying a default effort and a load-setting text past the old
    100-character bound is stored whole."""
    job_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO job_submissions "
                "(job_id,submitted_by,status,harbor_job_config) "
                "VALUES (:j,'length-owner','pending','{}'::jsonb)"
            ),
            {"j": job_id},
        )
        connection.execute(
            sa.text(
                "INSERT INTO job_gateway_routes "
                "(job_id,gateway_id,key_alias,model,protocol,secret_ref,"
                "model_default_reasoning_effort,model_load_cache_type_kv) "
                "VALUES (:j,'litellm-primary','ge-job-' || :j,'m','openai_compatible',"
                "'file:opaque',:text,:text)"
            ),
            {"j": job_id, "text": long_text},
        )
        stored = connection.execute(
            sa.text(
                "SELECT model_default_reasoning_effort, model_load_cache_type_kv "
                "FROM job_gateway_routes WHERE job_id = :j"
            ),
            {"j": job_id},
        ).one()
    assert tuple(stored) == (long_text, long_text)
