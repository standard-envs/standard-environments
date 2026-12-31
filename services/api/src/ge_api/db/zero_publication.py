"""Converge Zero's Postgres publication to the client schema's committed list.

`services/zero/publication.json` is generated from `schema.ts`; the migrate job calls
`converge` after Alembic so a table added to the schema is published and granted by
the merge that adds it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

import sqlalchemy as sa

#: services/api/src/ge_api/db/ -> the repository root.
REPO_ROOT = Path(__file__).resolve().parents[5]
PUBLICATION_FILE = REPO_ROOT / "services" / "zero" / "publication.json"
PUBLICATION_CHANNEL = "ge_zero_publication_changed"
#: Zero's own schema: its app id (`config.ts`, ZERO_APP_ID) and shard 0.
SHARD_SCHEMA = "ge_display_0"
#: Where Zero keeps its change log, and each column it has yet to copy.
CHANGE_SCHEMA = f"{SHARD_SCHEMA}/cdc"


class PublishedTable(TypedDict):
    """One published table and the columns the client names."""

    table: str
    columns: list[str]


class PublicationDocument(TypedDict):
    """publication.json, as `npm run publication` writes it from schema.ts."""

    publication: str
    zero_server_db_login: str
    #: What the Zero server reads with its own login and no browser is sent
    #: (`SERVER_READS` in `services/zero/src/publication.ts`); in no publication.
    server_reads: NotRequired[list[PublishedTable]]
    tables: list[PublishedTable]


def granted(document: PublicationDocument) -> list[PublishedTable]:
    """Every table the login reads: the published ones and the server's own reads."""
    return [*document["tables"], *document.get("server_reads", [])]


def quote(name: str) -> str:
    """A PostgreSQL identifier, quoted."""
    return '"' + name.replace('"', '""') + '"'


def load_document(path: Path = PUBLICATION_FILE) -> PublicationDocument:
    """The committed publication list."""
    return cast(PublicationDocument, json.loads(path.read_text()))


def published(connection: sa.Connection, publication: str) -> dict[str, list[str]]:
    """Each public table the publication holds, with its published columns sorted."""
    rows = connection.execute(
        sa.text(
            "SELECT tablename, attnames FROM pg_publication_tables "
            "WHERE pubname = :name AND schemaname = 'public'"
        ),
        {"name": publication},
    )
    return {table: sorted(columns) for table, columns in rows}


# Review (OpenCodeReview #3782): no atttypmod. Zero 1.12's change-source.js compares
# typeOID, notNull and pos (lines 1020, 1031), so varchar(10) -> varchar(20) keeps the
# copy, and moving the generation for it would force a needless full copy.
#: Each published column with what Zero 1.12 compares to keep its copy
#: (`getTableDifference`): table oid, attnum, type, NOT NULL and primary-key place.
REPLICA_COLUMNS = sa.text(
    "SELECT pb.tablename, c.oid, a.attname, a.attnum, a.atttypid, a.attnotnull, "
    "array_position(pk.conkey, a.attnum) FROM pg_publication_tables pb "
    "JOIN pg_namespace n ON n.nspname = pb.schemaname "
    "JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = pb.tablename "
    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = ANY(pb.attnames) "
    "LEFT JOIN pg_constraint pk ON pk.conrelid = c.oid AND pk.contype = 'p' "
    "WHERE pb.pubname = :name AND pb.schemaname = 'public'"
)
ReplicaShape = dict[
    str, tuple[int, tuple[str, ...], tuple[tuple[str, int, int, bool], ...]]
]


def replica_shape(rows: Iterable[Sequence[Any]]) -> ReplicaShape:
    """Per table, its oid, published key columns in key order and sorted column facts;
    Zero 1.12 without event triggers copies afresh when any of them differs."""
    tables: dict[str, tuple[int, list[tuple[int, str]], list[Any]]] = {}
    for table, oid, column, number, type_oid, not_null, key in rows:
        _, keys, columns = tables.setdefault(table, (oid, [], []))
        columns.append((column, number, type_oid, not_null))
        if key is not None:
            keys.append((key, column))
    return {
        table: (
            oid,
            tuple(column for _, column in sorted(keys)),
            tuple(sorted(columns)),
        )
        for table, (oid, keys, columns) in tables.items()
    }


def read_shape(connection: sa.Connection, publication: str) -> ReplicaShape:
    """`replica_shape` of the publication as the catalog holds it now."""
    return replica_shape(connection.execute(REPLICA_COLUMNS, {"name": publication}))


def notify(connection: sa.Connection, publication: str) -> None:
    """Advance durable history and queue a wake in the caller's DDL transaction."""
    # Earlier migration transactions can commit before the revision table exists.
    if connection.scalar(
        sa.text("SELECT to_regclass('public.zero_publication_revisions')")
    ):
        connection.execute(
            sa.text(
                "INSERT INTO public.zero_publication_revisions (name, generation) "
                "VALUES (:publication, 1) ON CONFLICT (name) DO UPDATE "
                "SET generation = zero_publication_revisions.generation + 1"
            ),
            {"publication": publication},
        )
    connection.execute(
        sa.text("SELECT pg_notify(:channel, :publication)"),
        {"channel": PUBLICATION_CHANNEL, "publication": publication},
    )


@contextmanager
def publication_notifications(
    connection: sa.Connection, publication: str | None = None
) -> Iterator[Callable[[], None]]:
    """Register before the replay guard; arm the fingerprint after the migration lock.
    Notify before each real commit, including one preceding an autocommit block."""
    name = publication or load_document()["publication"]
    before: ReplicaShape | None = None

    def arm() -> None:
        """Take the first snapshot only after the caller holds its migration lock."""
        nonlocal before
        before = read_shape(connection, name)

    def before_commit(current: sa.Connection) -> None:
        """Compare before the replay guard marks COMMIT started; failures can retry."""
        nonlocal before
        if (
            before is None
            or current.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
        ):
            return
        after = read_shape(current, name)
        if after != before:
            notify(current, name)
        before = after

    sa.event.listen(connection, "commit", before_commit)
    try:
        yield arm
    finally:
        sa.event.remove(connection, "commit", before_commit)


def grant_statements(document: PublicationDocument, login: str) -> list[str]:
    """One column-level SELECT grant per table *login* reads (`granted`)."""
    return [
        f"GRANT SELECT ({', '.join(map(quote, item['columns']))}) "
        f"ON {quote(item['table'])} TO {quote(login)}"
        for item in granted(document)
    ]


#: The login's SELECT grants on public tables, from the catalog ACLs (information_schema
#: shows only the current role's grants): (table, None) is table-level, else a column.
GRANTED_SELECTS = sa.text(
    "SELECT c.relname, NULL FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a "
    "WHERE n.nspname = 'public' AND a.privilege_type = 'SELECT' "
    "AND a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :login) "
    "UNION ALL SELECT c.relname, at.attname FROM pg_attribute at "
    "JOIN pg_class c ON c.oid = at.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(at.attacl) a "
    "WHERE n.nspname = 'public' AND a.privilege_type = 'SELECT' "
    "AND a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :login)"
)


#: The public tables the login may lock, which only `copy_grants` grants it.
MAINTAINED_TABLES = sa.text(
    "SELECT c.relname FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a "
    "WHERE n.nspname = 'public' AND a.privilege_type = 'MAINTAIN' "
    "AND a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :login) "
    "ORDER BY c.relname"
)


#: Whether the launcher has let this role read what Zero has yet to copy.
COPIES_READABLE = sa.text(
    "SELECT count(*) = 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :schema AND c.relname = 'backfilling' "
    "AND has_schema_privilege(n.oid, 'USAGE') AND has_table_privilege(c.oid, 'SELECT')"
)
# Review note (2026-12-31): an inactive slot counts, since Zero's own is inactive while
# Zero is down with the announcement unread. Zero drops one left inactive for 5 minutes.
#: Per table: whether Zero lists a column to copy, and the ages in transactions of the
#: table's last change and of the oldest one a slot of Zero's has yet to confirm.
COPY_STATE = sa.text(
    "SELECT c.relname, EXISTS ("
    f'SELECT 1 FROM {quote(CHANGE_SCHEMA)}."backfilling" b '
    'WHERE b."schema" = n.nspname AND b."table" = c.relname), age(c.xmin), ('
    "SELECT max(age(s.catalog_xmin)) FROM pg_replication_slots s "
    "WHERE NOT s.temporary AND s.database = current_database() "
    "AND starts_with(s.slot_name, :slots)) "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relname = ANY(:tables)"
)


def still_copying(
    connection: sa.Connection, document: PublicationDocument, login: str
) -> list[str]:
    """The published tables `copy_grants` lent *login* that Zero may not have copied
    yet: all of them while this role cannot read what Zero still owes."""
    listed = {item["table"] for item in document["tables"]}
    rows = connection.execute(MAINTAINED_TABLES, {"login": login})
    lent = [table for (table,) in rows if table in listed]
    if not connection.scalar(COPIES_READABLE, {"schema": CHANGE_SCHEMA}):
        return lent
    states = connection.execute(
        COPY_STATE, {"tables": lent, "slots": f"{SHARD_SCHEMA}_"}
    )
    # Zero lists a copy only once it reads the announcement, so a slot that has not
    # passed the change that lent the permissions may still have a copy to come.
    return sorted(
        table
        for table, pending, changed, unread in states
        if pending or (unread is not None and unread >= changed)
    )


def revoke_statements(
    connection: sa.Connection,
    document: PublicationDocument,
    login: str,
    copying: list[str],
) -> list[str]:
    """REVOKEs for every SELECT *login* holds beyond the columns `granted` lists, and
    for what `copy_grants` gave (`ctid`, MAINTAIN) on all but the *copying* tables."""
    wanted: dict[str, set[str]] = {}
    for item in granted(document):
        wanted.setdefault(item["table"], set()).update(item["columns"])
    for table in copying:
        wanted[table].add("ctid")
    extra: dict[str, set[str]] = {}
    statements = [
        f"REVOKE MAINTAIN ON {quote(table)} FROM {quote(login)}"
        for (table,) in connection.execute(MAINTAINED_TABLES, {"login": login})
        if table not in copying
    ]
    for table, column in connection.execute(GRANTED_SELECTS, {"login": login}):
        if column is None:
            statements.append(f"REVOKE SELECT ON {quote(table)} FROM {quote(login)}")
        elif column not in wanted.get(table, set()):
            extra.setdefault(table, set()).add(column)
    for table, columns in sorted(extra.items()):
        statements.append(
            f"REVOKE SELECT ({', '.join(map(quote, sorted(columns)))}) "
            f"ON {quote(table)} FROM {quote(login)}"
        )
    return statements


def set_table_statement(document: PublicationDocument) -> str:
    """The one statement that makes the publication hold exactly the listed tables."""
    listing = ", ".join(
        f"{quote(item['table'])} ({', '.join(map(quote, item['columns']))})"
        for item in document["tables"]
    )
    return f"ALTER PUBLICATION {quote(document['publication'])} SET TABLE {listing}"


def additions(
    held: dict[str, list[str]], wanted: dict[str, list[str]]
) -> list[str] | None:
    """The tables *wanted* adds or widens, or None when it also takes something away."""
    if any(not set(columns) <= set(wanted.get(t, ())) for t, columns in held.items()):
        return None
    return sorted(t for t, columns in wanted.items() if columns != held.get(t))


#: Whether the launcher has opened Zero's schema to this role (`in-place.ts`).
SHARD_OPEN = sa.text(
    "SELECT count(*) = 2 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :schema AND c.relname IN ('publishedSchema', 'shardConfig') "
    "AND has_schema_privilege(n.oid, 'USAGE') AND has_table_privilege(c.oid, 'SELECT')"
)


def applies_in_place(connection: sa.Connection, held: dict[str, list[str]]) -> bool:
    """Whether the running Zero applies announced changes and *held* is the list it was
    told of last; after a change nobody announced, only a full copy is right."""
    shard = quote(SHARD_SCHEMA)
    state = connection.execute(
        sa.text(
            'SELECT "ddlDetection", current '
            f'FROM {shard}."shardConfig", {shard}."publishedSchema"'
        )
    )
    detection, told = state.one()
    tables = [t for t in told["tables"] if t["schema"] == "public"]
    return detection and held == {t["name"]: sorted(t["columns"]) for t in tables}


def announce(connection: sa.Connection, document: PublicationDocument) -> None:
    """Publish the document's list and tell Zero what changed in the same transaction,
    so it copies only that."""
    shard = quote(SHARD_SCHEMA)
    # An index or type a migration changed is no part of this announcement.
    baseline = f'UPDATE {shard}."publishedSchema" SET current = {shard}.schema_specs()'
    connection.execute(sa.text(baseline))
    connection.execute(sa.text(set_table_statement(document)))
    connection.execute(sa.text(f"SELECT {shard}.update_schemas()"))


def copy_grants(tables: list[str], login: str) -> list[str]:
    """What Zero needs to lock and page through *tables* while it copies them; the
    first converge after the copy (`still_copying`) revokes both."""
    return [
        f"GRANT MAINTAIN, SELECT (ctid) ON {quote(table)} TO {quote(login)}"
        for table in tables
    ]


def converge(
    connection: sa.Connection, document: PublicationDocument | None = None
) -> str:
    """Grant the Zero server's login the listed columns and make the publication hold
    exactly the listed tables. Returns what it did; raises when it cannot."""
    document = document or load_document()
    name = document["publication"]
    exists = connection.execute(
        sa.text("SELECT 1 FROM pg_publication WHERE pubname = :name"), {"name": name}
    ).first()
    if exists is None:
        return f"skipped: publication {name} is not bootstrapped"
    login = document["zero_server_db_login"]
    has_login = connection.execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :login"), {"login": login}
    ).first()
    if has_login is None:
        raise RuntimeError(f"database role {login} does not exist")
    wanted = {item["table"]: sorted(item["columns"]) for item in document["tables"]}
    copying = still_copying(connection, document, login)
    privileges = [
        *revoke_statements(connection, document, login, copying),
        *grant_statements(document, login),
        "GRANT SELECT (name, generation) ON public.zero_publication_revisions "
        f"TO {quote(login)}",
    ]
    held = published(connection, name)
    if held == wanted:
        done = f"publication {name} already lists {len(wanted)} tables"
    elif (
        (changed := additions(held, wanted))
        and connection.scalar(SHARD_OPEN, {"schema": SHARD_SCHEMA})
        and applies_in_place(connection, held)
    ):
        announce(connection, document)
        privileges += copy_grants(changed, login)
        done = f"publication {name} changed in place: {', '.join(changed)}"
    else:
        connection.execute(sa.text(set_table_statement(document)))
        notify(connection, name)
        done = f"publication {name} now lists {len(wanted)} tables"
    # Privileges last: the ALTER holds each table's lock by then, and an autovacuum
    # holding that lock would wait on a privilege row written first and deadlock.
    for statement in privileges:
        connection.execute(sa.text(statement))
    if copying:
        done += f"; copy permissions kept on {', '.join(copying)}"
    return done
