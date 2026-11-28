"""Drop the length caps on a listed model's text and its job-route copies, and bound a
model id by btree key bytes. Revision ID: b6d2f8a4c1e7. Revises: 76fd0b31c29e."""

import sqlalchemy as sa
from alembic import op

revision = "b6d2f8a4c1e7"
down_revision = "76fd0b31c29e"
branch_labels = None
depends_on = None

_TEXT = "{column} IS NULL OR length({column}) {test}"
_OLD_TEXT = "BETWEEN 1 AND 100"
_NEW_TEXT = "> 0"


def _text(column: str, test: str) -> str:
    """One text column's non-empty-and-printable test, with *test* as its length part."""
    return _TEXT.format(column=column, test=test)


_LOAD_COLUMNS = ("cache_type_kv", "speculative_type", "gpu_memory_mode")


def _load(prefix: str, test: str, args_bound: str = "", tail: str = "") -> str:
    """The load-settings check body over the three text parts and the argument list."""
    parts = [f"({_text(prefix + name, test)})" for name in _LOAD_COLUMNS]
    if args_bound:
        args = prefix + "llama_extra_args"
        parts.append(f"({args} IS NULL OR {args_bound})")
    return " AND ".join(parts) + tail


_OLD_ARGS = "length(array_to_string({0}, '')) <= 32768"
_SLOTS = " AND (model_parallel_slots IS NULL OR model_parallel_slots > 0)"

#: (table, old name, old check, new name, new check); a model id keeps its name.
_CHECKS = (
    (
        "endpoint_models",
        "model_id_bounded",
        "length(model_id) BETWEEN 1 AND 500",
        "model_id_bounded",
        "octet_length(model_id) BETWEEN 1 AND 2600",
    ),
    *(
        (
            "endpoint_models",
            f"{column}_bounded",
            _text(column, _OLD_TEXT),
            f"{column}_not_empty",
            _text(column, _NEW_TEXT),
        )
        for column in (
            "default_reasoning_effort",
            "reasoning_style",
            "sampling_reasoning",
            "declared_quantization",
        )
    ),
    (
        "endpoint_models",
        "load_settings_bounded",
        _load("load_", _OLD_TEXT, _OLD_ARGS.format("load_llama_extra_args")),
        "load_settings_not_empty",
        _load("load_", _NEW_TEXT),
    ),
    (
        "user_cli_models",
        "harness_bounded",
        "length(harness) BETWEEN 1 AND 100",
        "harness_not_empty",
        "length(harness) > 0",
    ),
    *(
        (
            "job_gateway_routes",
            f"{column}_bounded",
            _text(column, _OLD_TEXT),
            f"{column}_not_empty",
            _text(column, _NEW_TEXT),
        )
        for column in ("model_quantization", "judge_model_quantization")
    ),
    (
        "job_gateway_routes",
        "model_default_reasoning_effort_bounded",
        _text("model_default_reasoning_effort", _OLD_TEXT),
        "model_default_reasoning_effort_not_empty",
        _text("model_default_reasoning_effort", _NEW_TEXT),
    ),
    (
        "job_gateway_routes",
        "sampling_reasoning_bounded",
        f"({_text('model_sampling_reasoning', _OLD_TEXT)}) AND "
        f"({_text('judge_model_sampling_reasoning', _OLD_TEXT)})",
        "sampling_reasoning_not_empty",
        f"({_text('model_sampling_reasoning', _NEW_TEXT)}) AND "
        f"({_text('judge_model_sampling_reasoning', _NEW_TEXT)})",
    ),
    (
        "job_gateway_routes",
        "model_load_settings_bounded",
        _load(
            "model_load_",
            _OLD_TEXT,
            _OLD_ARGS.format("model_load_llama_extra_args"),
            _SLOTS,
        ),
        "model_load_settings_valid",
        _load("model_load_", _NEW_TEXT, tail=_SLOTS),
    ),
)


def _name(table: str, name: str) -> str:
    """The constraint name `op.f` gives a check."""
    return f"ck_{table}_{name}"


def _swap(
    table: str, drop: str, add: str, check: str, *, not_valid: bool = False
) -> None:
    """Drop the check *drop* and add *add* with the body *check*."""
    op.drop_constraint(op.f(_name(table, drop)), table, type_="check")
    tail = " NOT VALID" if not_valid else ""
    op.execute(
        sa.text(
            f"ALTER TABLE {table} ADD CONSTRAINT {_name(table, add)} "
            f"CHECK ({check}){tail}"
        )
    )


def upgrade() -> None:
    """Replace each length check with its non-empty part; bound a model id by bytes."""
    # Each new check is implied by the one it replaces, so adding it NOT VALID skips
    # a scan under ACCESS EXCLUSIVE; VALIDATE after commit blocks no reads or writes.
    for table, old, _, new, new_check in _CHECKS:
        _swap(table, old, new, new_check, not_valid=True)
    with op.get_context().autocommit_block():
        for table, _, _, new, _ in _CHECKS:
            op.execute(
                sa.text(f"ALTER TABLE {table} VALIDATE CONSTRAINT {_name(table, new)}")
            )


def downgrade() -> None:
    """Restore each check, refusing while a row breaks one it would restore."""
    # A NOT VALID check still rejects the row's next update, so refuse up front.
    connection = op.get_bind()
    broken = [
        _name(table, old)
        for table, old, old_check, _, _ in _CHECKS
        if connection.scalar(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE NOT ({old_check}))")
        )
    ]
    if broken:
        raise RuntimeError("cannot downgrade: rows break " + ", ".join(sorted(broken)))
    for table, old, old_check, new, _ in _CHECKS:
        _swap(table, new, old, old_check)
