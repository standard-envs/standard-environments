"""Private masked snapshots for native trace upload and folder metadata listing."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

import httpx

from ge_cli import _push
from ge_cli._trace_discovery import discover_groups
from ge_cli_core.file_scrub import scrubbed_text_chunks
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES
from ge_cli_core.scrubber import (
    CredentialTooShort,
    Scrubber,
    has_credential_shape,
    nested_secrets,
)
from ge_cli_core.trace_layout import (
    TraceLayoutError,
    validate_trace_group_links,
    validate_trace_group_paths,
)

#: How the name of an environment variable that holds a secret ends, in any case.
#: Names with AUTH or CREDENTIALS are left out: they usually hold a socket or a path.
_SECRET_NAMES = ("KEY", "SECRET", "TOKEN", "PASSWORD")
# Review #4352 (5020662698): masking may miss a value that a tool has re-encoded, for
# example as base64. There is no end to the encodings, so the README and guide say so.


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """Identify a file and its content version without its access time."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _text_chunks(source: TextIO) -> Iterator[str]:
    """Read strict UTF-8 text, refusing binary NULs before anything is uploaded."""
    while text := source.read(_push.UPLOAD_CHUNK_BYTES):
        if "\x00" in text:
            raise _push.PushRefused(
                "trace input contains binary data; nothing uploaded"
            )
        yield text


def _stage(source: Path, destination: Path, scrubber: Scrubber) -> dict[str, Any]:
    """Write only masked text to a private snapshot and hash those exact bytes."""
    before = source.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise _push.PushRefused("trace input is not a regular file")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest, size = hashlib.sha256(), 0
    with source.open("r", encoding="utf-8", newline="") as reader:
        if _identity(os.fstat(reader.fileno())) != _identity(before):
            raise _push.PushRefused(
                "trace input changed while reading; nothing uploaded"
            )
        with destination.open("xb") as writer:
            os.fchmod(writer.fileno(), 0o600)
            for text in scrubbed_text_chunks(_text_chunks(reader), scrubber=scrubber):
                masked = text.encode("utf-8")
                writer.write(masked)
                digest.update(masked)
                size += len(masked)
        if _identity(source.stat(follow_symlinks=False)) != _identity(before):
            raise _push.PushRefused(
                "trace input changed while reading; nothing uploaded"
            )
    return {"digest": f"sha256:{digest.hexdigest()}", "size": size, "executable": False}


def credential_materials(*keys: str) -> list[str]:
    """Collect trace credentials and the tokens inside JSON bundles. A push refuses a
    given or provider value too short to mask; any other variable's is left out."""
    materials = [
        *keys,
        *(os.environ[n] for n in PROVIDER_CREDENTIAL_ENV_NAMES if os.environ.get(n)),
        *(
            value
            for name, value in os.environ.items()
            if name.upper().endswith(_SECRET_NAMES) and has_credential_shape(value)
        ),
    ]
    materials += [child for material in materials for child in nested_secrets(material)]
    return materials


def push(
    login: _push.Login,
    client: httpx.Client,
    paths: list[Path],
    *,
    folder: str,
    label: str | None = None,
) -> list[dict[str, Any]]:
    """Validate every masked snapshot, then upload and return group summaries."""
    folder = folder.strip()
    if not folder:
        raise _push.PushRefused("trace folder must not be empty")
    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    try:
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        scrubber = Scrubber(credential_materials(login.key))
        with tempfile.TemporaryDirectory(prefix="se-traces-", dir=cache) as temporary:
            staged = []
            for ordinal, group in enumerate(discover_groups(paths)):
                layout = validate_trace_group_paths(list(group))
                if any(scrubber(name) != name for name in group):
                    raise _push.PushRefused(
                        "trace file names contain credential material"
                    )
                root = Path(temporary) / str(ordinal)
                files = [
                    {"path": name, **_stage(source, root / name, scrubber)}
                    for name, source in group.items()
                ]

                def open_lines(name: str, root: Path = root) -> Iterator[str]:
                    """Read link metadata from this group's masked snapshot."""
                    with (root / name).open(encoding="utf-8") as stream:
                        yield from stream

                layout = validate_trace_group_links(layout, open_lines)
                staged.append((root, files, layout.lead_path))
            if not staged:
                raise _push.PushRefused("no trace groups found")
            metadata = {"kind": "trace_group", "folder": folder}
            if label is not None:
                metadata["label"] = label
            done: list[dict[str, Any]] = []
            for root, files, name in staged:
                try:
                    done.append(
                        _push.upload_files(
                            login, client, root, files, metadata, name=name
                        )
                    )
                except (_push.PushRefused, httpx.HTTPError, OSError) as exc:
                    ids = ", ".join(str(group["group_id"]) for group in done) or "none"
                    detail = str(exc)
                    if not detail.startswith(f"{name}: "):
                        detail = f"{name}: {detail}"
                    raise _push.PushRefused(
                        f"{detail}; already finalized groups: {ids}"
                    ) from exc
            return done
    except (TraceLayoutError, UnicodeError, CredentialTooShort, OSError) as exc:
        raise _push.PushRefused(
            "trace input could not be safely staged; nothing further uploaded"
        ) from exc


def list_traces(
    login: _push.Login, client: httpx.Client, folder: str | None = None
) -> list[dict[str, Any]]:
    """Read authorized folder details and group summaries."""
    if folder is not None:
        folder = folder.strip()
        if not folder:
            raise _push.PushRefused("trace folder must not be empty")
    response = client.get(f"{login.url}/trace-folders", headers=login.headers)
    if response.status_code != 200:
        raise _push.PushRefused(f"trace folders refused: {_push._detail(response)}")
    # Review finding shown invalid: the existing authorized list has summaries only,
    # and detail is one endpoint per folder; a batch API is outside this CLI ticket.
    details = []
    for row in response.json():
        if folder is not None and row["name"] != folder:
            continue
        detail = client.get(
            f"{login.url}/trace-folders/{quote(str(row['folder_id']), safe='')}",
            headers=login.headers,
        )
        if detail.status_code != 200:
            raise _push.PushRefused(f"trace folder refused: {_push._detail(detail)}")
        details.append(dict(detail.json()))
    return details
