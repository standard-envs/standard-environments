"""Autogenerate leaves alone the database tables that no class here maps."""

from __future__ import annotations

from collections.abc import Mapping

from ge_api.db.tables import Base


def autogenerate_reads(
    name: str | None, type_: str, _parents: Mapping[str, str | None]
) -> bool:
    """Whether autogenerate compares this name from the database with the classes.

    Tables whose class left this repository, and tables another build's migrations add,
    share the database. Dropping a table here takes a revision written by hand.
    """
    return type_ != "table" or name in Base.metadata.tables
