"""First-time Zero bootstrap through the API connector.

The migrate job converges every later change.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from sqlalchemy.engine import make_url

from ge_api.db import zero_publication
from ge_api.db.cloud_sql import CloudSqlCreator
from ge_api.settings import get_api_settings


def bootstrap_sql(
    runtime_user: str, database: str, *, grant_replication: bool = True
) -> str:
    """Render bootstrap.sql for *runtime_user* with the generated publication and
    grants; without *grant_replication* its role line goes (`mise run dev:zero`)."""
    document = zero_publication.load_document()
    publication = document["publication"].replace("'", "''")
    generated = "\n".join(
        [
            f"CREATE PUBLICATION {zero_publication.quote(document['publication'])};",
            *[
                f"{s};"
                for s in zero_publication.grant_statements(document, runtime_user)
            ],
            f"{zero_publication.set_table_statement(document)};",
            "GRANT SELECT (name, generation) ON public.zero_publication_revisions "
            f"TO {zero_publication.quote(runtime_user)};",
            "INSERT INTO public.zero_publication_revisions (name, generation) "
            f"VALUES ('{publication}', 1) ON CONFLICT (name) DO UPDATE "
            "SET generation = zero_publication_revisions.generation + 1;",
            f"SELECT pg_notify('{zero_publication.PUBLICATION_CHANNEL}', "
            f"'{publication}');",
        ]
    )
    sql = Path(__file__).with_suffix(".sql").read_text()
    sql = sql.replace("-- @zero-publication", generated)
    for key, value in {"zero_user": runtime_user, "database_name": database}.items():
        sql = sql.replace(f':"{key}"', '"' + value.replace('"', '""') + '"')
    # Locally `ge` renders this and may alter no role; zero-cache replicates as `ge`.
    left_out = ("\\",) if grant_replication else ("\\", "ALTER ROLE ")
    return "\n".join(line for line in sql.splitlines() if not line.startswith(left_out))


async def main(runtime_user: str) -> None:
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
        await connection.execute(bootstrap_sql(runtime_user, url.database))
    finally:
        if connection is not None:
            await connection.close()
        await creator.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-user", default=None)
    args = parser.parse_args()
    login = (
        args.runtime_user or zero_publication.load_document()["zero_server_db_login"]
    )
    asyncio.run(main(login))
