"""Mocked scan metadata and verdict handling using ordinary synthetic bytes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import passes
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.visitors import replacement_traverse
from test_upload_session_decisions import MemoryUploads

from ge_api.db.tables import ContentScan
from ge_api.services import upload_secrets as scan
from ge_api.services.bundle_stream import StreamedBundle
from ge_cli_core.secret_scan import AllowWorkSpent, Findings, platform_key, scan_rules
from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, digest_bytes
from ge_core.ports.storage import StoredObject

PREFIX = "synthetic"
RULES = scan_rules(platform_key(PREFIX))


def entry(store, path, data=b"ordinary text"):
    """A listed ordinary object held in the synthetic store."""
    return LayerEntry(path, store.keep(data), len(data), mode=REGULAR_MODE)


def bundle(*entries):
    """A streamed bundle with ordinary entries and no byte findings."""
    return StreamedBundle(
        StoredObject(digest=digest_bytes(b"manifest"), size_bytes=8),
        entries,
        sum(e.size or 0 for e in entries),
        frozenset(),
    )


@pytest.mark.parametrize("boundary", ["stream", "stored"], ids=["stream", "stored"])
async def test_scan_rule_validation_refusal(monkeypatch, boundary):
    """Propagate the classified rule-list refusal before scanning anything."""
    patterns = ["notes.txt"]
    refusal = Mock(return_value="invalid scan rules")
    reasons = Mock()
    monkeypatch.setattr(scan, "allow_limits_refusal", refusal)
    monkeypatch.setattr(scan, "_reasons", reasons)
    with pytest.raises(scan.UploadRefused, match="invalid scan rules"):
        if boundary == "stream":
            scan.member_scan(PREFIX, patterns)
        else:
            await scan.check_upload_secrets(MemoryUploads(), bundle(), allow=patterns)
    refusal.assert_called_once_with(patterns)
    reasons.assert_not_called()


async def test_scan_work_refusal_is_translated(monkeypatch):
    """The stored scan's classified matcher failure becomes an upload refusal."""
    store = MemoryUploads()
    streamed = bundle(entry(store, "notes.txt"))
    error = AllowWorkSpent("scan rule work exhausted")
    reasons = Mock(side_effect=error)
    monkeypatch.setattr(scan, "_reasons", reasons)
    with pytest.raises(scan.UploadRefused, match="scan rule work exhausted") as exc:
        await scan.check_upload_secrets(store, streamed)
    assert exc.value.__cause__ is error
    reasons.assert_called_once_with(store, streamed.entries, streamed.flagged, [], True)


def test_reasons_reports_classified_name(monkeypatch):
    """A name verdict from the classifier is reported with its own path."""
    store = MemoryUploads()
    ordinary = entry(store, "notes.txt")
    classified = entry(store, "other.txt")
    name_check = Mock(side_effect=lambda path: path == classified.path)
    monkeypatch.setattr(scan, "secret_name", name_check)
    assert list(scan._reasons(store, [ordinary, classified], frozenset())) == [
        "other.txt: credential file name"
    ]
    assert [call.args[0] for call in name_check.call_args_list] == [
        "notes.txt",
        "other.txt",
    ]
    assert not store.log


@pytest.mark.parametrize("archives", [True, False], ids=["reported", "external-policy"])
def test_reasons_archive_metadata_policy(archives):
    """A benign archive entry's metadata follows the caller's documented policy."""
    store = MemoryUploads()
    item = entry(store, "example.zip", b"ordinary fixture")
    reasons = scan._reasons(store, [item], frozenset(), archives=archives)
    assert list(reasons) == (
        [f"example.zip: {scan.NESTED_NOT_SCANNED}"] if archives else []
    )
    assert not store.log


@pytest.mark.parametrize(
    "case", ["size", "parse"], ids=["metadata-size", "metadata-parse"]
)
def test_reasons_refuses_classified_metadata_error(monkeypatch, case):
    """Refuse a metadata-size or parser verdict at the metadata boundary."""
    store = MemoryUploads()
    item = entry(store, "task.toml", b"[task]\nname='demo'\n")
    size_check = Mock(return_value="invalid metadata size" if case == "size" else None)
    parse = Mock(return_value="invalid metadata document")
    monkeypatch.setattr(scan, "task_toml_refusal", size_check)
    monkeypatch.setattr(scan, "toml_secrets", parse)
    with pytest.raises(
        scan.UploadRefused,
        match=f"invalid metadata {'size' if case == 'size' else 'document'}",
    ):
        scan._reasons(store, [item], frozenset())
    size_check.assert_called_once_with(item.size)
    if case == "size":
        parse.assert_not_called()
        assert not store.log
    else:
        assert store.log == [("range", item.digest, 0, item.size - 1)]
        assert parse.call_args.args[0] == store.objects[item.digest]
        assert isinstance(parse.call_args.args[1], Findings)


def test_stored_scan_missing_object():
    """The missing content address has the affected file's context."""
    store = MemoryUploads()
    item = entry(store, "notes.txt")
    del store.objects[item.digest]
    with pytest.raises(
        FileNotFoundError, match="notes.txt: .* is not in the content store"
    ) as exc:
        scan._stored_leaks(store, item, platform_key(PREFIX))
    assert isinstance(exc.value.__cause__, FileNotFoundError)
    assert store.log == [("read", item.digest, item.size)]


@pytest.mark.parametrize("flagged", [True, False], ids=["classified-finding", "clean"])
async def test_written_file_decisions(monkeypatch, flagged):
    """A preclassified read verdict is refused for a written file; clean writes pass."""
    store = MemoryUploads()
    first = entry(store, "notes.txt")
    second = entry(store, "other.txt", b"other ordinary text")
    folder = LayerEntry("folder", directory=True)
    monkeypatch.setattr(
        scan,
        "get_settings",
        lambda: SimpleNamespace(identity=SimpleNamespace(api_key_prefix=PREFIX)),
    )
    outcomes = {first.digest: flagged, second.digest: False}

    def stored(storage, item, platform):
        """Classify actual stored object identity using the injected verdict."""
        assert storage is store
        assert platform.pattern == platform_key(PREFIX).pattern
        assert storage.objects[item.digest]
        return outcomes[item.digest]

    classify = Mock(side_effect=stored)
    monkeypatch.setattr(scan, "_stored_leaks", classify)
    if flagged:
        with pytest.raises(
            scan.SecretsRefused, match="notes.txt: looks like a credential"
        ):
            await scan.check_written_files(store, [folder, first, second])
    else:
        assert await scan.check_written_files(store, [folder, first, second]) is None
    assert [call.args[1] for call in classify.call_args_list] == [first, second]


class VerdictRows:
    """Filter Core selects against verdict rows; apply the actual bulk insert values."""

    def __init__(self, *rows):
        """Keep row identities and the lookup/commit/insert sequence."""
        self.rows = list(rows)
        self.log = []
        self.inserted = []

    async def connection(self):
        """Return the fake Core connection for the session."""
        return self

    async def commit(self):
        """Record completion of the lookup before the object reads."""
        self.log.append("commit")

    async def execute(self, statement):
        """Evaluate the supplied predicate, projection or literal bulk insert."""
        if isinstance(statement, sa.Select):
            self.log.append("select")
            (table,) = statement.get_final_froms()
            assert table.compare(ContentScan.__table__)

            def mapped(node):
                """Map Core columns to the same ORM attributes for passes()."""
                if isinstance(node, sa.Column) and node.table.compare(
                    ContentScan.__table__
                ):
                    return getattr(ContentScan, node.key).__clause_element__()
                return None

            predicate = sa.select(ContentScan).where(
                replacement_traverse(statement.whereclause, {}, mapped)
            )
            columns = [column.key for column in statement.selected_columns]
            return Result(
                tuple(getattr(row, key) for key in columns)
                for row in self.rows
                if passes(row, predicate)
            )
        assert isinstance(statement, sa.Insert)
        assert statement.table.compare(ContentScan.__table__)
        assert type(statement._post_values_clause).__name__ == "OnConflictDoNothing"
        keys = statement._select_names
        values = []
        for expr in statement.select.selected_columns:
            if isinstance(expr, BindParameter):
                values.append(expr.value)
            else:
                assert expr.name == "unnest"
                (arg,) = expr.clauses
                values.append(arg.value)
        length = len(next(v for v in values if isinstance(v, list)))
        columns = [v if isinstance(v, list) else [v] * length for v in values]
        self.log.append("insert")
        for record in zip(*columns, strict=True):
            fields = dict(zip(keys, record, strict=True))
            if not any(
                (row.digest, row.rules) == (fields["digest"], fields["rules"])
                for row in self.rows
            ):
                self.rows.append(ContentScan(**fields))
                self.inserted.append(fields)
        return Result()


def verdict(item, flagged, *, rules=RULES, size=None):
    """A cached scan decision for a digest, scanner version and declared size."""
    return ContentScan(
        digest=item.digest,
        rules=rules,
        size_bytes=item.size if size is None else size,
        flagged=flagged,
    )


async def test_flagged_stored_uses_current_verdicts(monkeypatch):
    """Cached and freshly classified objects retain their own file identities."""
    store = MemoryUploads()
    known = entry(store, "known.txt", b"ordinary known")
    fresh = entry(store, "fresh.txt", b"ordinary fresh")
    alternate = LayerEntry("again.txt", fresh.digest, fresh.size, mode=REGULAR_MODE)
    named = entry(store, "named.txt", b"ordinary named")
    other = entry(store, "other.txt", b"ordinary unrelated")
    db = VerdictRows(
        verdict(known, True),
        verdict(fresh, False, rules="a" * 64),
        verdict(other, True),
    )
    monkeypatch.setattr(scan, "name_matters", lambda path: path == named.path)
    outcomes = {fresh.digest: True, named.digest: False}

    def classify(storage, item, platform):
        """Return the preclassified result of the selected ordinary object."""
        assert storage is store and platform.pattern == platform_key(PREFIX).pattern
        assert db.log[:2] == ["select", "commit"]
        assert item.digest in storage.objects
        return outcomes[item.digest]

    fake = Mock(side_effect=classify)
    monkeypatch.setattr(scan, "_stored_leaks", fake)
    got = await scan.flagged_stored(
        db,
        store,
        [known, fresh, alternate, named, LayerEntry("folder", directory=True)],
        PREFIX,
    )
    assert got == frozenset({"known.txt", "fresh.txt", "again.txt"})
    assert {call.args[1] for call in fake.call_args_list} == {fresh, named}
    assert db.inserted == [
        {
            "digest": fresh.digest,
            "rules": RULES,
            "size_bytes": fresh.size,
            "flagged": True,
        }
    ]
    assert db.log == ["select", "commit", "insert"]


async def test_flagged_stored_failure_stops_pending_reads(monkeypatch):
    """A classified read failure stops pending work and does not record a verdict."""
    store = MemoryUploads()
    items = [entry(store, "alpha.txt", b"one"), entry(store, "beta.txt", b"two")]
    db = VerdictRows()
    error = FileNotFoundError("content unavailable")
    first = min(items, key=lambda item: item.digest)

    def classified(storage, item, platform):
        """Return the preclassified failure only for its own object."""
        assert storage is store and platform.pattern == platform_key(PREFIX).pattern
        if item == first:
            raise error
        assert item in items
        return False

    reader = Mock(side_effect=classified)
    monkeypatch.setattr(scan, "_stored_leaks", reader)

    async def blocking(fn, *args):
        """Run the injected failing seam without starting a worker thread."""
        return fn(*args)

    monkeypatch.setattr(scan, "run_blocking", blocking)
    with pytest.raises(FileNotFoundError, match="content unavailable") as exc:
        await scan.flagged_stored(db, store, items, PREFIX)
    assert exc.value is error
    assert reader.call_count == 1
    reader.assert_called_once_with(store, first, platform_key(PREFIX))
    assert db.log == ["select", "commit"] and not db.inserted


async def test_cached_verdict_insert_preserves_existing():
    """The bulk insert stores new decisions without overwriting existing ones."""
    store = MemoryUploads()
    known = entry(store, "known.txt", b"one")
    fresh = entry(store, "fresh.txt", b"two")
    db = VerdictRows(verdict(known, True))
    await scan.record_verdicts(
        db,
        RULES,
        {(fresh.digest, fresh.size): False, (known.digest, known.size): False},
    )
    assert db.inserted == [
        {
            "digest": fresh.digest,
            "rules": RULES,
            "size_bytes": fresh.size,
            "flagged": False,
        }
    ]
    assert [(row.digest, row.flagged) for row in db.rows] == [
        (known.digest, True),
        (fresh.digest, False),
    ]
    await scan.record_verdicts(db, RULES, {})
    assert db.log == ["insert"]
