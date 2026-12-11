"""MCP catalogue index rows, source descriptions and the one ingest path."""

import hashlib
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api import cli
from ge_api.db.tables import McpCatalogServer, McpCatalogVersion
from ge_api.services import mcp_catalog
from ge_api.services.mcp_catalog import (
    CatalogEntry,
    catalog_rows,
    describe,
    ingest_server,
)
from ge_cli_core.harness_package import CredentialsFound, pack

HEADER = (
    "name\tgroup\tpath\tlanguage\ttransport\tupstream\tversion_or_pin\t"
    "tool_count\tneeds_credentials\tnotes\n"
)


def _row(name: str, group: str, *, notes: str = "", count: str = "3", creds="no"):
    """One index.tsv line in the extract's own column order."""
    return (
        f"{name}\t{group}\t{group}/{name}\tpython\tstdio\thttps://x\tv1\t"
        f"{count}\t{creds}\t{notes}\n"
    )


def test_catalog_rows_drop_what_the_skip_rules_name(tmp_path):
    """arco, the repair benchmark and rows noted as not MCP never reach the list."""
    (tmp_path / "index.tsv").write_text(
        HEADER
        + _row("world", "arco")
        + _row("broken", "bundles/mcp-repairbench")
        + _row("gym", "bundles/navital-gym", notes="not MCP: a REST shim")
        + _row("helper", "simworld", notes="not an MCP server, a library")
        + _row("calendar", "arcology", notes="MCP over http")
        + _row("Chat_Box", "mcp-atlas", count="", creds="unknown")
        + _row("drive", "enterpriseops", creds="yes")
    )

    rows = catalog_rows(tmp_path)

    assert [entry.slug for entry, _ in rows] == [
        "arcology-calendar",
        "mcp-atlas-chat-box",
        "enterpriseops-drive",
    ]
    assert rows[0][1] == tmp_path / "arcology/calendar"
    assert rows[0][0].needs_credentials is False
    assert rows[1][0].tool_count is None and rows[1][0].needs_credentials is None
    assert rows[2][0].needs_credentials is True and rows[2][0].tool_count == 3


def test_catalog_rows_read_quote_characters_as_text(tmp_path):
    """An unbalanced quote in a cell must not swallow the rows after it."""
    (tmp_path / "index.tsv").write_text(
        HEADER + _row("a", "g", notes='"beta build') + _row("b", "g") + _row("c", "g")
    )
    assert [entry.slug for entry, _ in catalog_rows(tmp_path)] == ["g-a", "g-b", "g-c"]


def test_slug_joins_group_and_name_into_one_lowercase_word_run():
    """Separators of any kind become one hyphen, so two groups' names never clash."""
    entry = CatalogEntry("Foo__Bar", "bundles/enterprise-bench-l1-l2-v2", "py", "s")
    assert entry.slug == "bundles-enterprise-bench-l1-l2-v2-foo-bar"
    assert CatalogEntry("calendar", "archipelago", "py", "s").slug != (
        CatalogEntry("calendar", "enterpriseops", "py", "s").slug
    )


def test_describe_prefers_the_shallowest_manifest_over_the_readme():
    """A root package.json describes the server; nested and test manifests do not."""
    files = {
        "package.json": b'{"description": " Root server ", "license": "MIT"}',
        "sub/pyproject.toml": b'[project]\ndescription = "nested"\n',
        "README.md": b"# Title\n\nReadme prose.\n",
    }
    found = describe(files)
    assert (found.description, found.license) == ("Root server", "MIT")


def test_describe_reads_pyproject_licence_tables_and_package_metadata():
    """A licence table's text and a METADATA Summary both count as manifests."""
    files = {
        "pyproject.toml": b'[project]\nlicense = {text = "Apache-2.0"}\n',
        "pkg/METADATA": b"Name: x\nSummary: From metadata\n",
    }
    found = describe(files)
    assert (found.description, found.license) == ("From metadata", "Apache-2.0")


def test_describe_falls_back_to_readme_prose_and_the_licence_file():
    """Headings, badges and lists are skipped; the first prose paragraph is joined."""
    files = {
        "package.json": b"{not json",
        "README.md": (
            b"# Server\n\n[![badge](x)](y)\n\n- a list\n\nFirst real\nparagraph.\n\n"
            b"Second one.\n"
        ),
        "LICENSE": b"\n  MIT License\n\nCopyright\n",
    }
    found = describe(files)
    assert found.description == "First real paragraph."
    assert found.license == "MIT License"


def test_describe_skips_setext_headings_and_fenced_code():
    """An underlined title and a fence holding a blank line are not prose."""
    readme = b"My Server\n=========\n\n```bash\n\nnpm install\n```\n\nReal prose.\n"
    assert describe({"README.md": readme}).description == "Real prose."


def test_describe_skips_numbered_steps_and_plus_bullets():
    """Ordered setup steps and `+` items are lists, not the server's summary."""
    readme = b"# Server\n\n1. Install\n2. Run\n\n3) Serve\n\n+ item\n\nReal prose.\n"
    assert describe({"README.md": readme}).description == "Real prose."


def test_describe_skips_a_manifest_nested_too_deep_to_parse():
    """A manifest that overflows the parser is skipped like any malformed one."""
    files = {
        "package.json": b"[" * 100_000,
        "pyproject.toml": b"a = " + b"[" * 100_000,
        "README.md": b"Prose.\n",
    }
    assert describe(files).description == "Prose."


class _Undecodable(bytes):
    """File bytes that fail the test when anything decodes them."""

    def decode(self, *args: object, **kwargs: object) -> str:
        """Fail: `describe` decodes a file for its fields only when it is a manifest."""
        raise AssertionError("decoded a file that is not a manifest")


def test_describe_decodes_only_manifests():
    """A collected file that is not a manifest is never decoded for manifest fields."""
    files = {
        "package.json": b'{"description": "Server."}',
        "data.bin": _Undecodable(b"\x00" * 64),
    }
    assert describe(files).description == "Server."


def test_describe_skips_tool_registrations_in_root_test_files():
    """A root `test.py`, `tests.ts` or `conftest.py` registers fixtures, not tools."""
    files = {
        "server.py": b'@mcp.tool("real")\n',
        "test.py": b'@mcp.tool("test_only")\n',
        "tests.ts": b'server.tool("ts_test_only", h)\n',
        "conftest.py": b'@mcp.tool("fixture_only")\n',
    }
    assert describe(files).tool_names == ["real"]


def test_describe_ignores_readmes_and_licences_in_tests_and_dependencies():
    """A fixture's README or a vendored LICENSE does not describe the server."""
    files = {
        "tests/README.md": b"Fixture folder.\n",
        "node_modules/x/LICENSE": b"MIT\n",
        "main.py": b"print(1)\n",
    }
    assert describe(files) == mcp_catalog.Description(None, None, [])


def test_describe_never_returns_text_postgres_refuses():
    """A README holding NUL bytes is not text, and a manifest's NUL is dropped."""
    assert describe({"README.md": "A server".encode("utf-16")}).description is None
    files = {"package.json": b'{"description": "a\\u0000b", "license": "M\\u0000IT"}'}
    assert (describe(files).description, describe(files).license) == ("ab", "MIT")


def test_describe_has_nothing_to_say_without_manifests_or_readme():
    """No manifest, README or licence file leaves every field empty."""
    assert describe({"main.py": b"print(1)\n"}) == mcp_catalog.Description(
        None, None, []
    )


def test_describe_collects_tool_names_outside_tests_and_dependencies():
    """Python decorators, Tool(name=) and TS registrations count; tests do not."""
    files = {
        "server.py": (
            b'@mcp.tool("send_mail")\nasync def a(): ...\n'
            b"@server.tool()\nasync def list_events(): ...\n"
            b'TOOLS = [Tool(name="search")]\n'
        ),
        "src/index.ts": b'server.registerTool("create_page", {})\n',
        "tests/test_server.py": b'@mcp.tool("fixture_only")\n',
        "src/index.test.ts": b'server.tool("spec_only")\n',
        "node_modules/sdk/index.js": b'server.tool("vendored")\n',
    }
    assert describe(files).tool_names == [
        "create_page",
        "list_events",
        "search",
        "send_mail",
    ]


ENTRY = CatalogEntry("calendar", "archipelago", "python", "http", tool_count=7)
FILES = {"README.md": b"A calendar server.\n", "server.py": b"print(1)\n"}


def _stored(files=FILES):
    """The digest and size the real packer gives *files*."""
    archive = pack(files)
    return "sha256:" + hashlib.sha256(archive).hexdigest(), len(archive)


def _session(server=None, version=None):
    """A session whose get answers the server row, then the version row."""
    session = Mock()
    session.get = AsyncMock(
        side_effect=lambda table, key: server if table is McpCatalogServer else version
    )
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=ENTRY.slug)
    session.rollback = AsyncMock()
    session.commit = AsyncMock()
    return session


def _storage(digest, size):
    """A store whose write returns the given digest and size."""
    storage = Mock()
    storage.put_bytes = AsyncMock(
        return_value=SimpleNamespace(digest=digest, size_bytes=size)
    )
    return storage


def _row_for(digest, size, **changed):
    """The row a previous ingest of ENTRY and FILES wrote."""
    values = dict(
        name="calendar",
        group_name="archipelago",
        language="python",
        transport="http",
        upstream=None,
        version_or_pin=None,
        tool_count=7,
        needs_credentials=None,
        description="A calendar server.",
        license=None,
        tool_names=[],
        digest=digest,
        size_bytes=size,
    )
    values.update(changed)
    return SimpleNamespace(**values)


async def test_an_unchanged_server_writes_nothing():
    """Same bytes and metadata: no CAS write, no statement, no commit."""
    digest, size = _stored()
    session, storage = _session(_row_for(digest, size)), _storage(digest, size)

    assert await ingest_server(session, storage, ENTRY, FILES) is False

    storage.put_bytes.assert_not_awaited()
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_a_new_digest_is_stored_and_indexed_in_one_transaction():
    """A first sight writes CAS once, upserts the row, records the version, commits."""
    digest, size = _stored()
    session, storage = _session(), _storage(digest, size)

    assert await ingest_server(session, storage, ENTRY, FILES) is True

    storage.put_bytes.assert_awaited_once()
    assert storage.put_bytes.await_args.args[0] == pack(FILES)
    writes = [*session.scalar.await_args_list, *session.execute.await_args_list]
    tables = [call.args[0].table.name for call in writes]
    assert tables == ["mcp_catalog_servers", "mcp_catalog_versions"]
    session.commit.assert_awaited_once()


async def test_a_metadata_change_on_known_bytes_skips_the_store():
    """A digest the server already held is not written again; the row still updates."""
    digest, size = _stored()
    session = _session(
        _row_for(digest, size, tool_count=6),
        McpCatalogVersion(slug=ENTRY.slug, digest=digest, size_bytes=size),
    )
    storage = _storage(digest, size)

    assert await ingest_server(session, storage, ENTRY, FILES) is True

    storage.put_bytes.assert_not_awaited()
    assert session.scalar.await_count == session.execute.await_count == 1
    session.commit.assert_awaited_once()


async def test_a_slug_another_server_holds_is_refused():
    """Two names that normalise to one slug never overwrite each other."""
    digest, size = _stored()
    held = _row_for(digest, size, group_name="archipelago-calendar", name="x")
    session, storage = _session(held), _storage(digest, size)

    with pytest.raises(ValueError, match="already names archipelago-calendar/x"):
        await ingest_server(session, storage, ENTRY, FILES)

    storage.put_bytes.assert_not_awaited()
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_a_slug_taken_after_the_read_is_refused_by_the_upsert():
    """The upsert updates only a row naming the same group and name, so a second first
    ingest racing the read above is refused instead of overwriting the first."""
    digest, size = _stored()
    session, storage = _session(), _storage(digest, size)
    session.scalar.return_value = None

    with pytest.raises(ValueError, match="already names another server"):
        await ingest_server(session, storage, ENTRY, FILES)

    upsert = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    where = str(upsert).split("DO UPDATE SET", 1)[1].split(" WHERE ", 1)[1]
    assert where.startswith("mcp_catalog_servers.group_name = ")
    assert " AND mcp_catalog_servers.name = " in where
    bound = [upsert.params[name] for name in re.findall(r"%\((\w+)\)s", where)]
    assert bound == ["archipelago", "calendar"]
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_the_read_transaction_ends_before_the_archive_upload():
    """No pooled connection stays checked out while CAS takes the upload."""
    digest, size = _stored()
    session, storage = _session(), _storage(digest, size)
    order = Mock()
    order.attach_mock(session.rollback, "rollback")
    order.attach_mock(storage.put_bytes, "put_bytes")

    await ingest_server(session, storage, ENTRY, FILES)

    assert [name for name, *_ in order.mock_calls] == ["rollback", "put_bytes"]


async def test_an_empty_source_is_refused():
    """No files is no server: nothing is read, packed, stored or indexed."""
    session, storage = _session(), _storage(*_stored())
    with pytest.raises(ValueError, match="no files"):
        await ingest_server(session, storage, ENTRY, {})
    session.get.assert_not_awaited()
    storage.put_bytes.assert_not_awaited()


async def test_a_name_and_group_without_a_letter_or_digit_are_refused():
    """An empty slug would key every such server to one row, on either write path."""
    session, storage = _session(), _storage(*_stored())
    with pytest.raises(ValueError, match="letter or digit"):
        await ingest_server(
            session, storage, CatalogEntry("__", "//", "py", "s"), FILES
        )
    session.get.assert_not_awaited()


async def test_blank_text_is_null_on_every_write_path():
    """A pushed blank upstream matches the null the sync stores, so nothing rewrites."""
    digest, size = _stored()
    session, storage = _session(_row_for(digest, size)), _storage(digest, size)
    blank = CatalogEntry(
        "calendar", "archipelago", "python", "http", " ", "", tool_count=7
    )
    assert await ingest_server(session, storage, blank, FILES) is False


async def test_a_tool_count_outside_its_column_is_refused():
    """The int4 column's range is checked before the database answers with a 500."""
    session, storage = _session(), _storage(*_stored())
    entry = CatalogEntry("calendar", "archipelago", "python", "http", tool_count=2**31)
    with pytest.raises(ValueError, match="Tool count"):
        await ingest_server(session, storage, entry, FILES)


async def test_a_server_holding_credentials_is_refused_before_any_write():
    """The credential scan is the rule: a finding stops the server, nothing stored."""
    files = {"config.py": b'TOKEN = "ghp_' + b"a" * 36 + b'"\n'}
    session, storage = _session(), _storage(*_stored(files))

    with pytest.raises(CredentialsFound):
        await ingest_server(session, storage, ENTRY, files)

    storage.put_bytes.assert_not_awaited()
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_a_store_answering_other_bytes_refuses_the_index_write():
    """A digest or size mismatch from CAS never reaches the catalogue row."""
    digest, size = _stored()
    session, storage = _session(), _storage(digest, size + 1)

    with pytest.raises(ValueError, match="differs"):
        await ingest_server(session, storage, ENTRY, FILES)

    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()


def _sync(monkeypatch, outcomes: dict[str, object]):
    """Point the CLI at a fake tally for each server's planned outcome."""
    from ge_api.services.mcp_catalog import SyncTally

    refused, failed = [], []
    stored = unchanged = 0
    for name, result in outcomes.items():
        if isinstance(result, CredentialsFound):
            refused.append((f"g-{name}", str(result)))
        elif isinstance(result, Exception):
            failed.append((f"g-{name}", str(result)))
        elif result:
            stored += 1
        else:
            unchanged += 1

    async def sync(root, **kwargs):
        """Return the tally the outcomes describe."""
        return SyncTally(
            stored=stored,
            unchanged=unchanged,
            refused=tuple(refused),
            failed=tuple(failed),
        )

    monkeypatch.setattr(cli, "sync_catalog", sync)
    return cli._run_mcp_catalog_sync(SimpleNamespace(root=Path("index")))


async def test_sync_succeeds_when_only_the_credential_scan_refused(monkeypatch, capsys):
    """A refusal is the rule working: it is named, tallied, and exits 0."""
    refusal = CredentialsFound("Remove credentials before uploading: x")
    code = await _sync(monkeypatch, {"a": True, "b": refusal, "c": False})
    out = capsys.readouterr().out.splitlines()
    assert code == 0
    assert "refused g-b: Remove credentials before uploading: x" in out
    assert out[-1] == "stored=1 unchanged=1 refused=1 failed=0"


async def test_sync_fails_when_a_server_fails_for_another_reason(monkeypatch, capsys):
    """Any other refusal is a failure the operator must look at: exit 1."""
    code = await _sync(monkeypatch, {"a": ValueError("bad path"), "b": True})
    captured = capsys.readouterr()
    assert code == 1
    assert "failed g-a: bad path" in captured.err
    assert captured.out.splitlines()[-1] == "stored=1 unchanged=0 refused=0 failed=1"


async def test_sync_reports_any_other_error_and_carries_on(monkeypatch, capsys):
    """A storage or database error fails that server only; the rest still sync."""
    code = await _sync(monkeypatch, {"a": RuntimeError("store down"), "b": True})
    captured = capsys.readouterr()
    assert code == 1
    assert "failed g-a: store down" in captured.err
    assert captured.out.splitlines()[-1] == "stored=1 unchanged=0 refused=0 failed=1"


async def test_sync_collects_a_server_the_index_places_outside_its_folder(
    tmp_path, monkeypatch
):
    """The operator's index names servers on other mounts, as the real extract does."""
    from ge_api.services import mcp_catalog

    elsewhere, root = tmp_path / "staging" / "srv", tmp_path / "extract"
    elsewhere.mkdir(parents=True)
    root.mkdir()
    (elsewhere / "main.py").write_bytes(b"x\n")
    (root / "index.tsv").write_text(
        HEADER + f"srv\tg\t{elsewhere}\tpython\tstdio\t\t\t\tno\t\n"
    )
    collected = []

    @asynccontextmanager
    async def scope():
        yield Mock()

    async def ingest(session, storage, entry, files, **kwargs):
        """Record what the sync collected for the server."""
        collected.append((entry.slug, dict(files)))
        return True

    monkeypatch.setattr(mcp_catalog, "session_scope", scope)
    monkeypatch.setattr(mcp_catalog, "ingest_server", ingest)
    tally = await mcp_catalog.sync_catalog(root, storage=Mock())
    assert tally.stored == 1
    assert collected == [("g-srv", {"main.py": b"x\n"})]


async def test_the_sync_loop_tallies_refusals_and_failures_and_carries_on(
    tmp_path, monkeypatch
):
    """A refused server and a failed one are named; later servers still sync."""
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "main.py").write_bytes(b"x\n")
    (tmp_path / "index.tsv").write_text(
        HEADER
        + "a\tg\ta\tpython\tstdio\t\t\t\tno\t\n"
        + "b\tg\tb\tpython\tstdio\t\t\t\tno\t\n"
        + "c\tg\tc\tpython\tstdio\t\t\t\tno\t\n"
    )

    @asynccontextmanager
    async def scope():
        yield Mock()

    async def ingest(session, storage, entry, files, **kwargs):
        """Refuse g-a, fail g-b, store g-c."""
        if entry.slug == "g-a":
            raise CredentialsFound("Remove credentials before uploading: x")
        if entry.slug == "g-b":
            raise RuntimeError("store down")
        return True

    monkeypatch.setattr(mcp_catalog, "session_scope", scope)
    monkeypatch.setattr(mcp_catalog, "ingest_server", ingest)
    tally = await mcp_catalog.sync_catalog(tmp_path, storage=Mock())

    assert tally.stored == 1
    assert tally.refused == (("g-a", "Remove credentials before uploading: x"),)
    assert tally.failed == (("g-b", "store down"),)


async def test_the_sync_walks_the_index_and_folders_off_the_event_loop(
    tmp_path, monkeypatch
):
    """The index read and each folder walk run in a worker thread, not the loop."""
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "main.py").write_bytes(b"x\n")
    (tmp_path / "index.tsv").write_text(
        HEADER + "srv\tg\tsrv\tpython\tstdio\t\t\t\tno\t\n"
    )
    real_rows, real_files = mcp_catalog.catalog_rows, mcp_catalog.local_files
    threads: list[threading.Thread] = []

    def rows(root):
        """Read the index off the event loop's thread."""
        threads.append(threading.current_thread())
        return real_rows(root)

    def files(path):
        """Collect one folder off the event loop's thread."""
        threads.append(threading.current_thread())
        return real_files(path)

    @asynccontextmanager
    async def scope():
        yield Mock()

    async def ingest(session, storage, entry, collected, **kwargs):
        """Store without touching the database."""
        return True

    monkeypatch.setattr(mcp_catalog, "catalog_rows", rows)
    monkeypatch.setattr(mcp_catalog, "local_files", files)
    monkeypatch.setattr(mcp_catalog, "session_scope", scope)
    monkeypatch.setattr(mcp_catalog, "ingest_server", ingest)
    await mcp_catalog.sync_catalog(tmp_path, storage=Mock())

    assert threads
    assert all(thread is not threading.main_thread() for thread in threads)


async def test_the_sync_command_parses_and_dispatches(tmp_path, monkeypatch):
    """`ge-ingest mcp-catalog-sync --root` reaches the sync with its root as a Path."""
    seen = []

    async def sync(args):
        """Record the parsed arguments."""
        seen.append(args.root)
        return 0

    monkeypatch.setattr(cli, "_run_mcp_catalog_sync", sync)
    monkeypatch.setattr(cli, "dispose_engine", AsyncMock())
    assert await cli._main(["mcp-catalog-sync", "--root", str(tmp_path)]) == 0
    assert seen == [tmp_path]


async def test_sync_without_root_reads_the_configured_index(tmp_path, monkeypatch):
    """With no --root, GE_API_MCP_CATALOG_INDEX_ROOT names the index folder."""
    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: SimpleNamespace(mcp_catalog_index_root=tmp_path),
    )
    roots = []

    async def sync(root, **kwargs):
        """Record the configured root."""
        roots.append(root)
        from ge_api.services.mcp_catalog import SyncTally

        return SyncTally()

    monkeypatch.setattr(cli, "sync_catalog", sync)
    assert await cli._run_mcp_catalog_sync(SimpleNamespace(root=None)) == 0
    assert roots == [tmp_path]


async def test_sync_without_a_root_says_how_to_name_one(monkeypatch, capsys):
    """Neither --root nor the setting: exit 2 before touching storage."""
    monkeypatch.setattr(
        cli, "get_api_settings", lambda: SimpleNamespace(mcp_catalog_index_root=None)
    )
    monkeypatch.setattr(cli, "build_object_storage", Mock(side_effect=AssertionError))
    assert await cli._run_mcp_catalog_sync(SimpleNamespace(root=None)) == 2
    assert "GE_API_MCP_CATALOG_INDEX_ROOT" in capsys.readouterr().err


async def test_mcp_catalog_start_dispatches(monkeypatch, capsys):
    """`ge-ingest mcp-catalog-start` starts the workflow and prints its id."""

    class Workflow:
        async def start_mcp_catalog_sync(self):
            """Return the stable handle without a Temporal server."""

            class Handle:
                id = "mcp-catalog-sync"

            return Handle()

    monkeypatch.setattr(
        cli, "TemporalDatasetWorkflowClient", lambda settings: Workflow()
    )
    monkeypatch.setattr(cli, "dispose_engine", AsyncMock())
    assert await cli._main(["mcp-catalog-start"]) == 0
    assert "mcp-catalog-sync" in capsys.readouterr().out
