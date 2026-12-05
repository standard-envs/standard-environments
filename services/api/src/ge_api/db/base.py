"""Declarative base and the conventions every table inherits.

Three things are set here rather than per-table because inconsistency in any of
them is expensive later.

**Constraint naming.** Alembic cannot drop a constraint that Postgres named for
it, so unnamed constraints become undroppable in a migration. The convention
below makes every name deterministic, which is also what turns an
IntegrityError into a readable one: `ck_listings_price_non_negative` says what
broke, `ck_listings_1` does not.

**Digest columns.** `sha256:<64 hex>` is Harbor's form (`DatasetTaskRef.digest`)
and `ge_core.models.common.Digest` validates it in Python. `digest_check()`
puts the same rule in the database, so a bundle we accept is one Harbor can
also resolve -- a digest that passes Pydantic but not Postgres would be a task
we index and cannot run.

**Enums.** Every enum type is generated from the `ge_core` StrEnum that defines
it, never retyped. Two lists of the same labels drift, and the drift surfaces
as a row that Pydantic accepts and Postgres rejects.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ge_core.config import get_settings
from ge_core.models.common import DIGEST_PATTERN

#: Postgres regex form of the digest pattern shared with `ge_core`. Derived
#: rather than retyped: two copies of this string would drift, and the drift
#: would only show up as a task that indexes but will not run.
PG_DIGEST_REGEX = DIGEST_PATTERN

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = sa.MetaData(naming_convention=NAMING_CONVENTION)


def current_deployment() -> str:
    """This stack's deployment name, stamped on the rows only its worker may start."""
    return get_settings().deployment


def digest_check(column: str) -> sa.CheckConstraint:
    """Table-level `sha256:<hex>` format check for *column*.

    Written to tolerate NULL so the same helper serves required and optional
    digest columns; nullability is the column's own business.
    """
    return sa.CheckConstraint(
        f"{column} IS NULL OR {column} ~ '{PG_DIGEST_REGEX}'",
        name=f"{column}_format",
    )


def uuid_array(ids: Iterable[UUID]) -> sa.BindParameter[list[UUID]]:
    """One array bind for any number of ids (asyncpg binds at most 32767 parameters)."""
    return sa.literal(list(ids), sa.ARRAY(sa.Uuid))


def text_array(values: Iterable[str]) -> sa.BindParameter[list[str]]:
    """One array bind for any number of strings, as `uuid_array` is for ids."""
    return sa.literal(list(values), sa.ARRAY(sa.Text))


def in_arrays(
    columns: Sequence[sa.ColumnExpressionArgument[Any]],
    *arrays: sa.BindParameter[Any],
) -> sa.ColumnElement[bool]:
    """Whether *columns* equal one position across *arrays*: a tuple `IN` of any size
    in one bind per column, as `uuid_array` is for a single column."""
    return sa.tuple_(*columns).in_(
        sa.select(*(sa.func.unnest(array) for array in arrays))
    )


def created_at() -> Mapped[datetime]:
    """Server-side creation timestamp.

    `server_default` rather than a Python default so rows written by a
    migration, a fixture, or psql all get one -- a nullable created_at is how
    "order by created_at" quietly stops being a total order.
    """
    return mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
    )


def pg_enum(enum_cls: type[StrEnum], name: str) -> sa.Enum:
    """A native Postgres enum whose labels come from a `ge_core` StrEnum.

    `values_callable` is what makes the stored labels the enum's *values*
    (`can_review`) rather than its member names (`CAN_REVIEW`) -- the values are
    what the API speaks, so they are what the database should store.
    """
    return sa.Enum(
        enum_cls,
        name=name,
        values_callable=lambda e: [member.value for member in e],
    )


class StrEnumText[T: StrEnum](sa.TypeDecorator[T]):
    """Validate on bind and decode on load for a checked TEXT `StrEnum` column."""

    impl = sa.Text
    cache_ok = True

    def __init__(self, enum_type: type[T]) -> None:
        """Keep the `StrEnum` class used to validate binds and decode rows."""
        super().__init__()
        self.enum_type = enum_type

    def process_bind_param(self, value: T | str | None, dialect: Dialect) -> str | None:
        """Validate enum membership before writing the text value."""
        del dialect
        return None if value is None else self.enum_type(value).value

    def process_result_value(self, value: str | None, dialect: Dialect) -> T | None:
        """Decode stored text into its `StrEnum` member."""
        del dialect
        return None if value is None else self.enum_type(value)


#: Timestamps we receive rather than generate (Harbor's `started_at`, a
#: reviewer's `decided_at`). Always timezone-aware: a naive timestamp in a
#: system that spans a CLI, a worker, and a cluster is a bug waiting for a
#: daylight-saving boundary.
Timestamp = sa.DateTime(timezone=True)
