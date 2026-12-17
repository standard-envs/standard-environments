"""A Harbor installed the way the images install it: pip, from a staged wheel."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_cli_core.harbor import pin as pin_module

#: The wheel `stage_harbor_wheels` builds at the pinned fork commit.
WHEEL_NAME = "harbor-0.22.0-py3-none-any.whl"


def staged_wheel(root: Path, body: bytes = b"harbor wheel") -> Path:
    """A wheel file under `root/stage`, named as the real staged wheel is."""
    stage = root / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    wheel = stage / WHEEL_NAME
    wheel.write_bytes(body)
    return wheel


def archive_record(
    wheel: Path, *, legacy_hash: str | None = None, hashes: str | None = None
) -> str:
    """pip's PEP 610 record for `pip install /stage/<wheel>`, as prod's ge-api-1
    holds it (2026-09-30): `archive_info` with both `hash` and `hashes`."""
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    return json.dumps(
        {
            "archive_info": {
                "hash": legacy_hash if legacy_hash is not None else f"sha256={digest}",
                "hashes": {"sha256": hashes if hashes is not None else digest},
            },
            "url": f"file:///stage/{wheel.name}",
        }
    )


def legacy_archive_record(wheel: Path) -> str:
    """The same record from an installer that writes only the deprecated `hash`."""
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    return json.dumps(
        {
            "archive_info": {"hash": f"sha256={digest}"},
            "url": f"file:///stage/{wheel.name}",
        }
    )


def install_harbor(monkeypatch: pytest.MonkeyPatch, record: str) -> None:
    """Make `installed_harbor_commit` read `record` as harbor's `direct_url.json`."""
    files = {"direct_url.json": record}
    monkeypatch.setattr(
        pin_module,
        "distribution",
        lambda _name: SimpleNamespace(read_text=files.get),
    )


def keep_manifest(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    commit: str,
    wheels: list[Path],
    url: str = "https://github.com/standard-envs/harbor-patches",
) -> Path:
    """Write the manifest with the production writer and point pin.py at it."""
    out = root / "opt-ge"
    out.mkdir(parents=True, exist_ok=True)
    pin = pin_module.HarborPin(kind="git", version=None, url=url, commit=commit)
    path = pin_module.write_wheel_manifest(pin, wheels, out)
    monkeypatch.setattr(pin_module, "WHEEL_MANIFEST_PATH", path)
    return path


def no_manifest(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Point pin.py at a manifest path that does not exist."""
    monkeypatch.setattr(pin_module, "WHEEL_MANIFEST_PATH", root / "absent.json")
