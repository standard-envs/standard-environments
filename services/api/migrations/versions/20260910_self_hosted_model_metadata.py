"""Record self-hosted model build metadata."""

import sqlalchemy as sa
from alembic import op

revision = "b3e52d479c10"
down_revision = "98bf4c72d1a0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_gateway_routes", sa.Column("model_quantization", sa.Text()))
    op.add_column(
        "job_gateway_routes", sa.Column("judge_model_quantization", sa.Text())
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_model_quantization_bounded"),
        "job_gateway_routes",
        "model_quantization IS NULL OR length(model_quantization) BETWEEN 1 AND 100",
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_judge_model_quantization_bounded"),
        "job_gateway_routes",
        "judge_model_quantization IS NULL OR "
        "length(judge_model_quantization) BETWEEN 1 AND 100",
    )
    op.add_column("endpoint_models", sa.Column("model_format", sa.Text()))
    op.add_column("endpoint_models", sa.Column("quantization", sa.Text()))
    op.add_column("endpoint_models", sa.Column("training_context_length", sa.Integer()))
    op.add_column("endpoint_models", sa.Column("parameter_count", sa.BigInteger()))
    op.add_column("endpoint_models", sa.Column("size_bytes", sa.BigInteger()))
    op.add_column("endpoint_models", sa.Column("parallel_slots", sa.Integer()))
    op.add_column("endpoint_models", sa.Column("speculative_decoding", sa.Boolean()))
    op.add_column("endpoint_models", sa.Column("server_build", sa.Text()))
    op.create_check_constraint(
        op.f("ck_endpoint_models_training_context_length_positive"),
        "endpoint_models",
        "training_context_length IS NULL OR training_context_length > 0",
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_parameter_count_positive"),
        "endpoint_models",
        "parameter_count IS NULL OR parameter_count > 0",
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_size_bytes_positive"),
        "endpoint_models",
        "size_bytes IS NULL OR size_bytes > 0",
    )
    op.create_check_constraint(
        op.f("ck_endpoint_models_parallel_slots_positive"),
        "endpoint_models",
        "parallel_slots IS NULL OR parallel_slots > 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_job_gateway_routes_judge_model_quantization_bounded"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_job_gateway_routes_model_quantization_bounded"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_column("job_gateway_routes", "judge_model_quantization")
    op.drop_column("job_gateway_routes", "model_quantization")
    op.drop_constraint(
        op.f("ck_endpoint_models_parallel_slots_positive"),
        "endpoint_models",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_endpoint_models_size_bytes_positive"),
        "endpoint_models",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_endpoint_models_parameter_count_positive"),
        "endpoint_models",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_endpoint_models_training_context_length_positive"),
        "endpoint_models",
        type_="check",
    )
    op.drop_column("endpoint_models", "size_bytes")
    op.drop_column("endpoint_models", "parameter_count")
    op.drop_column("endpoint_models", "training_context_length")
    op.drop_column("endpoint_models", "quantization")
    op.drop_column("endpoint_models", "model_format")
    op.drop_column("endpoint_models", "server_build")
    op.drop_column("endpoint_models", "speculative_decoding")
    op.drop_column("endpoint_models", "parallel_slots")
