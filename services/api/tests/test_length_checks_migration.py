"""The length checks on listed models are dropped; the model id keeps its key bound."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.db.tables import EndpointModel, ModelEndpoint, User, UserCliModels
from ge_api.testing import temporary_migrated_database
from ge_core.models.self_hosted import (
    MODEL_ID_MAX_BYTES,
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


def test_listed_values_past_the_old_lengths_store_and_the_id_keeps_its_byte_bound(
    database_url: str,
) -> None:
    """One past each old bound is stored; an id over 2,600 bytes is refused."""
    with temporary_migrated_database(database_url, purpose="length-checks") as url:
        engine = _engine(url)
        try:
            endpoint_id = _endpoint(engine)
            long_text = "t" * 101
            with engine.begin() as connection:
                connection.execute(_model(endpoint_id, "m" * MODEL_ID_MAX_BYTES))
                # 1,300 two-byte characters are exactly 2,600 bytes.
                connection.execute(_model(endpoint_id, "é" * 1300))
                connection.execute(
                    _model(
                        endpoint_id,
                        "m" * 501,
                        default_reasoning_effort=long_text,
                        reasoning_style=long_text,
                        sampling_reasoning=long_text,
                        declared_quantization=long_text,
                        load_cache_type_kv=long_text,
                        load_speculative_type=long_text,
                        load_gpu_memory_mode=long_text,
                        load_llama_extra_args=["a" * 33_000],
                    )
                )
                connection.execute(
                    sa.insert(User).values(
                        user_id="cli-owner", role=Role.CONTRIBUTOR, display_name="c"
                    )
                )
                connection.execute(
                    sa.insert(UserCliModels).values(
                        user_id="cli-owner", harness="h" * 101
                    )
                )

            _store_a_route(engine, long_text)

            for oversize in ("m" * (MODEL_ID_MAX_BYTES + 1), "é" * 1301):
                with (
                    pytest.raises(sa.exc.IntegrityError, match="model_id_bounded"),
                    engine.begin() as connection,
                ):
                    connection.execute(_model(endpoint_id, oversize))
            for column in ("reasoning_style", "declared_quantization"):
                with (
                    pytest.raises(sa.exc.IntegrityError, match=f"{column}_not_empty"),
                    engine.begin() as connection,
                ):
                    connection.execute(_model(endpoint_id, "empty", **{column: ""}))
            with (
                pytest.raises(sa.exc.IntegrityError, match="harness_not_empty"),
                engine.begin() as connection,
            ):
                connection.execute(
                    sa.insert(UserCliModels).values(user_id="cli-owner", harness="")
                )
            for table, name in RESTORED[1:]:
                found = _check(engine, table, name)
                assert found is None, (name, found)
            definition = _check(engine, "endpoint_models", RESTORED[0][1])
            assert definition is not None
            assert "octet_length" in definition[0]
            assert "2600" in definition[0]
            for table, name in NEW:
                found = _check(engine, table, name)
                assert found is not None and found[1] is True, name
        finally:
            engine.dispose()


def test_rollback_refuses_rows_that_break_a_restored_check_then_restores_them(
    database_url: str,
) -> None:
    """A row over an old bound refuses the downgrade; once cut, each check returns."""
    with temporary_migrated_database(database_url, purpose="length-rollback") as url:
        config = _alembic_config(url)
        engine = _engine(url)
        try:
            endpoint_id = _endpoint(engine)
            with engine.begin() as connection:
                connection.execute(_model(endpoint_id, "m" * 501))
                connection.execute(
                    _model(endpoint_id, "keep", reasoning_style="r" * 101)
                )
                connection.execute(
                    _model(endpoint_id, "args", load_llama_extra_args=["a" * 33_000])
                )
                connection.execute(
                    sa.insert(User).values(
                        user_id="cli-owner", role=Role.CONTRIBUTOR, display_name="c"
                    )
                )
                connection.execute(
                    sa.insert(UserCliModels).values(
                        user_id="cli-owner", harness="h" * 101
                    )
                )

            with pytest.raises(RuntimeError, match="cannot downgrade") as refused:
                command.downgrade(config, PARENT)

            message = str(refused.value)
            for name in (
                "model_id_bounded",
                "reasoning_style_bounded",
                "load_settings_bounded",
                "harness_bounded",
            ):
                assert name in message
            for table, name in RESTORED[1:]:
                assert _check(engine, table, name) is None

            with engine.begin() as connection:
                connection.execute(
                    sa.update(EndpointModel)
                    .where(EndpointModel.model_id == "m" * 501)
                    .values(model_id="m" * 500)
                )
                connection.execute(
                    sa.update(EndpointModel)
                    .where(EndpointModel.model_id == "keep")
                    .values(reasoning_style="r" * 100)
                )
                connection.execute(
                    sa.update(EndpointModel)
                    .where(EndpointModel.model_id == "args")
                    .values(load_llama_extra_args=["a" * 100])
                )
                connection.execute(sa.update(UserCliModels).values(harness="h" * 100))

            command.downgrade(config, PARENT)

            for table, name in RESTORED:
                found = _check(engine, table, name)
                assert found is not None and found[1] is True, name
            with engine.begin() as connection:
                connection.execute(
                    sa.update(EndpointModel)
                    .where(EndpointModel.model_id == "keep")
                    .values(display_name="edited")
                )
            with (
                pytest.raises(sa.exc.IntegrityError, match="model_id_bounded"),
                engine.begin() as connection,
            ):
                connection.execute(_model(endpoint_id, "m" * 501))

            command.upgrade(config, REVISION)

            assert _check(engine, "endpoint_models", RESTORED[1][1]) is None
        finally:
            engine.dispose()


def test_the_upgrade_adds_each_check_not_valid_and_validates_it_after_a_commit(
    database_url: str,
) -> None:
    """Each add skips the table scan under its exclusive lock; VALIDATE runs after."""
    import io

    buffer = io.StringIO()
    config = _alembic_config(database_url)
    config.output_buffer = buffer
    command.upgrade(config, f"{PARENT}:{REVISION}", sql=True)
    lines = buffer.getvalue().splitlines()

    for _, name in NEW:
        added = next(i for i, line in enumerate(lines) if f"CONSTRAINT {name} " in line)
        assert lines[added].rstrip().endswith("NOT VALID;"), name
        validated = next(
            i for i, line in enumerate(lines) if f"VALIDATE CONSTRAINT {name}" in line
        )
        assert validated > added, name
        # The adds' exclusive locks are committed away before any validation scan.
        assert any(line.strip() == "COMMIT;" for line in lines[added:validated]), name
