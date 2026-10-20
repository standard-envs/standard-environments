"""Apply Zero's explicit publication and runtime grants through the API connector."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from sqlalchemy.engine import make_url

from ge_api.db.cloud_sql import CloudSqlCreator
from ge_api.settings import get_api_settings


def bootstrap_sql(
    runtime_user: str, database: str, *, upgrade_comparisons: bool = False
) -> str:
    """Quote the two PostgreSQL identifiers without invoking a shell or psql."""
    path = (
        Path(__file__).with_name("upgrade-comparisons.sql")
        if upgrade_comparisons
        else Path(__file__).with_suffix(".sql")
    )
    sql = path.read_text()
    for key, value in {"zero_user": runtime_user, "database_name": database}.items():
        sql = sql.replace(f':"{key}"', '"' + value.replace('"', '""') + '"')
    return "\n".join(line for line in sql.splitlines() if not line.startswith("\\"))


async def main(runtime_user: str, *, upgrade_comparisons: bool = False) -> None:
    """Use an explicitly configured migrator identity; never open a side proxy."""
    settings = get_api_settings()
    if not settings.cloud_sql_instance:
        raise ValueError(
            "GE_API_CLOUD_SQL_INSTANCE is required for publication bootstrap"
        )
    url = make_url(settings.required_database_url())
    if not url.database or not url.username or url.username == runtime_user:
        raise ValueError(
            "Configure the migrator IAM user and a different Zero runtime user"
        )
    creator = CloudSqlCreator(
        settings.cloud_sql_instance,
        settings.required_database_url(),
        settings.cloud_sql_impersonate,
    )
    connection = None
    try:
        connection = await creator()
        await connection.execute(
            bootstrap_sql(
                runtime_user, url.database, upgrade_comparisons=upgrade_comparisons
            )
        )
    finally:
        if connection is not None:
            await connection.close()
        await creator.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-user", required=True)
    parser.add_argument("--upgrade-comparisons", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.runtime_user, upgrade_comparisons=args.upgrade_comparisons))
