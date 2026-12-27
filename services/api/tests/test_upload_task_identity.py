"""Authenticated names from the packed upload's declaration and CAS bytes."""

from __future__ import annotations

import io
import tarfile
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from harbor.models.task.config import TaskConfig
from harbor.publisher.packager import Packager

from ge_api.routers import bundles
from ge_api.services.bundles import PreparedBundle
from ge_cli_core.secret_scan import MAX_TASK_TOML_BYTES
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_entries, materialise_bundle, read_bundle_files
from ge_core.ports.identity import Principal, Role

_SOURCE = (
    b'[metadata]\r\nexample = """\r\n[task]\r\nname = "widget"\r\n"""\r\n'
    b"[task] # actual declaration\r\n\"name\" = 'widget' # identity\r\n"
    b'description = """first\r\nsecond"""\r\n'
    b'[[task.authors]]\r\nname = "Other org"\r\n'
)
_SETTINGS = SimpleNamespace(
    settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="synthetic"))
)


@pytest.fixture
def packed(monkeypatch, bundle_storage):
    """Run the packed handler with real storage and mocked request and DB boundaries."""
    accepted: list[PreparedBundle] = []

    async def index(_session, _principal, prepared):
        """Capture the candidate passed to the real index boundary."""
        accepted.append(prepared)
        return SimpleNamespace(created=False, task=SimpleNamespace(task_id="fixture"))

    monkeypatch.setattr(bundles, "index_prepared_bundle", index)
    monkeypatch.setattr(bundles, "record_upload", AsyncMock())
    monkeypatch.setattr(bundles, "ingest_response", AsyncMock())

    async def upload(raw: bytes, user: str, bundle_dir: Path) -> PreparedBundle:
        """Pack a real task tree, then exercise the handler as this principal."""
        (bundle_dir / "task.toml").write_bytes(raw)
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            archive.add(bundle_dir, arcname=".")

        async def stream(*_args, **_kwargs):
            """Supply the request's packed archive."""
            yield payload.getvalue()

        monkeypatch.setattr(bundles, "_bundle_part", stream)
        await bundles.ingest(
            Principal(user_id=user, role=Role.CONTRIBUTOR),
            object(),
            bundle_storage,
            None,
            Response(),
            _SETTINGS,
            None,
        )
        return accepted[-1]

    return upload


async def test_packed_bare_name_is_a_distinct_canonical_bundle_per_pusher(
    packed, bundle_dir: Path, bundle_storage: LocalFileStorage, tmp_path: Path
) -> None:
    """Bind only the real name to each pusher before versioning and Harbor reads."""
    first = await packed(_SOURCE, "publisher-a", bundle_dir)
    repeat = await packed(_SOURCE, "publisher-a", bundle_dir)
    second = await packed(_SOURCE, "publisher-b", bundle_dir)
    assert (bundle_dir / "task.toml").read_bytes() == _SOURCE
    explicit = _SOURCE.replace(
        b"'widget' # identity", b"'publisher-a/widget' # identity"
    )
    control = await packed(explicit, "publisher-b", bundle_dir)
    assert (
        first.metadata.qualified_name
        == repeat.metadata.qualified_name
        == "publisher-a/widget"
    )
    assert second.metadata.qualified_name == "publisher-b/widget"
    assert first.digest == repeat.digest == control.digest != second.digest
    assert first.archive_digest == repeat.archive_digest == control.archive_digest
    assert first.archive_digest != second.archive_digest
    assert first.stored.size_bytes == control.stored.size_bytes

    held = await read_bundle_files(bundle_storage, first.archive_digest, ["task.toml"])
    assert held["task.toml"] == explicit
    expected = tomllib.loads(_SOURCE.decode())
    expected["task"]["name"] = "publisher-a/widget"
    assert tomllib.loads(held["task.toml"].decode()) == expected

    first_entries = await bundle_entries(bundle_storage, first.archive_digest)
    second_entries = await bundle_entries(bundle_storage, second.archive_digest)
    assert [e for e in first_entries if e.path != "task.toml"] == [
        e for e in second_entries if e.path != "task.toml"
    ]
    tree = await materialise_bundle(
        bundle_storage, first.archive_digest, tmp_path / "pull"
    )
    config = TaskConfig.model_validate_toml((tree / "task.toml").read_text())
    assert config.task is not None and config.task.name == "publisher-a/widget"
    assert f"sha256:{Packager.compute_content_hash(tree)[0]}" == first.digest


@pytest.mark.parametrize("name", [b'""', b'"bad name"', b'".."', b"1.2", b'["widget"]'])
async def test_malformed_bare_upload_stops_before_index(
    packed, bundle_dir, name
) -> None:
    """A malformed declaration fails through the pre-existing HTTP refusal shape."""
    with pytest.raises(HTTPException) as exc:
        await packed(b"[task]\nname = " + name + b"\n", "publisher", bundle_dir)
    assert exc.value.status_code == 422
    assert "[task] name" in exc.value.detail or "task identity" in exc.value.detail


@pytest.mark.parametrize(
    ("extra_bytes", "plugin"),
    [(0, False), (1, False), (0, True)],
    ids=["fits", "name-overflow", "stamp-overflow"],
)
async def test_packed_bare_name_keeps_stored_toml_in_upload_limit(
    packed, bundle_dir: Path, bundle_storage: LocalFileStorage, extra_bytes, plugin
) -> None:
    """Check the same declaration-size rule on the qualified and stamped bytes."""
    source = b'[task]\nname = "widget"\n'
    if plugin:
        source += b'[[metadata.team.plugins]]\nsource = "team/plugins/sample"\n'
        files = bundle_dir / "team/plugins/sample"
        files.mkdir(parents=True)
        (files / "worker.txt").write_text("Offline fixture.\n")
    target = MAX_TASK_TOML_BYTES - len(b"publisher/") + extra_bytes
    source += b"#" + b" " * (target - len(source) - 2) + b"\n"

    if extra_bytes or plugin:
        with pytest.raises(HTTPException) as exc:
            await packed(source, "publisher", bundle_dir)
        assert exc.value.status_code == 422
        assert f"task.toml is past {MAX_TASK_TOML_BYTES} bytes" in exc.value.detail
    else:
        prepared = await packed(source, "publisher", bundle_dir)
        held = await read_bundle_files(
            bundle_storage, prepared.archive_digest, ["task.toml"]
        )
        assert len(held["task.toml"]) == MAX_TASK_TOML_BYTES
        repeated = await packed(held["task.toml"], "publisher", bundle_dir)
        assert repeated.archive_digest == prepared.archive_digest
