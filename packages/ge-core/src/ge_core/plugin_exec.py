"""Run one in-app plugin once in the `ge-plugin-run` container: the CLI runs inside a
Cloud Run sandbox holding only the run's HOME; this trusted side keeps cloud access."""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import IO, Any, Protocol, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from ge_cli_core.file_scrub import READ_BYTES, scrubbed_run_file
from ge_cli_core.native_projection_registry import incremental_projector_for
from ge_cli_core.scrub_cuts import before_open_match
from ge_cli_core.secret_scan import DEFAULT_KEY_PREFIX, LeakScan, platform_key
from ge_core import native_trace
from ge_core.adapters.batch_plugin_jobs import SANDBOX_IMAGE_ENV
from ge_core.agy_usage import agy_counters, agy_usage
from ge_core.bundle import MAX_BUNDLE_ENTRIES, skill_reference_parts
from ge_core.claude_plugins import CLAUDE_PLUGINS_DIR, copy_skills
from ge_core.claude_result import claude_result_text
from ge_core.claude_usage import claude_usage
from ge_core.cli_listing import (
    MAX_SIGNIN_BYTES,
    listing_row,
    rotated_signin,
    rotation_of_bytes,
)
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    encode_layer_manifest,
)
from ge_core.live.plugin_role import RoleLiveConfig, run_role_process
from ge_core.native_trace import event_lines
from ge_core.native_trace import mask_text as _masked
from ge_core.pinned_clis import (
    PinnedCli,
    PluginRun,
    child_env,
    make_home,
    open_plain_file,
    pinned_cli,
    plugin_binary,
    read_plain_bytes,
)
from ge_core.plugin_atif import AtifLimitExceeded, atif_bytes, atif_bytes_from_stream
from ge_core.plugin_atif import mask_trajectory as mask_trajectory
from ge_core.plugin_step import (
    RoleFiles,
    RoleOutcome,
    StepContext,
    StepOutcome,
    load_step,
)
from ge_core.plugin_trigger import google_token
from ge_core.ports.gateway_route import GATEWAY_PROTOCOL_DEFINITIONS, GatewayChannel
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    RUN_FILES_LIST,
    STAGE_CONCURRENCY,
    Plugin,
    RoleSpec,
    copy_skill,
    file_entry,
    plugin,
    plugins_root,
)
from ge_core.skill_refinement import is_normalized_relative

logger = logging.getLogger(__name__)

#: The container's one input: a `PluginOrder` as JSON.
ORDER_ENV = "GE_PLUGIN_ORDER"
#: How much of the CLI's stderr a failed run keeps.
ERROR_TAIL_BYTES = 4096
#: Cloud Run's sandbox launcher (gen2, `--sandbox-launcher`); egress needs it as root.
SANDBOX = Path("/usr/local/gcp/bin/sandbox")
#: Whether the Batch lane's `docker run` of a role makes Docker's init PID 1, which
#: reaps orphans; the alert-triage eval's `main` follows it (STA-356).
DOCKER_ROLE_INIT = True


@dataclass(frozen=True, slots=True)
class DockerSandbox:
    """A Batch VM's dockerd as the sandbox: a container of *image* per role command."""

    image: str


Launcher = Path | DockerSandbox


def sandbox_launcher() -> Launcher:
    """Docker on the Batch lane (its image in the env), else Cloud Run's launcher."""
    image = os.environ.get(SANDBOX_IMAGE_ENV)
    return DockerSandbox(image) if image else SANDBOX


#: The sandbox inherits no env; PATH and shared caches are explicit (review note:
#: every sandbox runs in `images/plugin-run`, where both dirs are world-readable).
SANDBOX_PATH = "/usr/local/bin:/usr/bin:/bin"
SANDBOX_COREPACK_HOME = "/opt/corepack"
SANDBOX_UV_PYTHON_INSTALL_DIR = "/opt/uv-python"


def sandbox_env(cli: PinnedCli, home: Path) -> dict[str, str]:
    """Build sandbox env: `child_env` plus PATH and shared tool caches."""
    return {
        **child_env(cli, home),
        "PATH": SANDBOX_PATH,
        "COREPACK_HOME": SANDBOX_COREPACK_HOME,
        "UV_PYTHON_INSTALL_DIR": SANDBOX_UV_PYTHON_INSTALL_DIR,
    }


#: Where a run's HOME and logs go: the sandbox refuses to bind-mount `/root`, `/home`
#: and `/var/lib` sources, and takes `/work` (probed 2026-10-12).
WORK_DIR = Path("/work/plugin-run")
#: An API key is read from this 0600 file inside the sandbox, never passed in argv.
_KEY_FILE = ".plugin-api-key"
#: A runner row's `{run_dir}` and `{prompt_file}`, under HOME; its trace globs name
#: the folder.
RUN_DIR = "harness-run"
PROMPT_FILE = "prompt.txt"
#: A report has no byte total (owner, 2026-10-21): files move one at a time, never
#: whole. The per-file caps below bound what a reader opens; filing applies the same.
#: The encoded manifest a reader opens (the API's MAX_MANIFEST_BYTES).
MAX_REPORT_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_REPORT_FILE_BYTES = 2 * 1024 * 1024
# Artifact limits also govern uploaded and retained reports without a plugin manifest;
# keep their reader/publication contract independent of the currently installed plugin.
REPORT_FILE_LIMITS = {"metrics.json": 16 * 1024 * 1024}
#: Exports the key file as the row's env name, then runs the CLI.
_WITH_KEY = 'export "$0=$(cat "$HOME/.plugin-api-key")"; exec "$@"'


class CredentialKind(StrEnum):
    """How the admin's credential reaches the CLI."""

    SIGNIN = "signin"
    API_KEY = "api_key"


class RoleRoute(BaseModel):
    """A later role's route in an order: its CLI, model and credential, and the secret
    version holding its key; the first role's are the order's own fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str
    cli: str
    model: str
    effort: str | None = None
    credential: CredentialKind
    secret_version: str
    gateway_base_url: str | None = None


class PluginOrder(BaseModel):
    """What one run does: the worker writes it, the container reads it; no secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    analysis_id: UUID
    plugin: str
    #: The manifest version that staged the skill; the image must ship the same one.
    version: str
    target: str
    target_ids: tuple[str, ...]
    #: The staged skill overlay, `cas:<digest>/<folder>`.
    skill: str
    cli: str
    model: str
    effort: str | None = None
    credential: CredentialKind
    #: The Secret Manager version holding the sign-in file or API key.
    secret_version: str
    cas_bucket: str
    cas_project: str
    #: The job's Google project ID, for a plugin with a `[step]`; a secret version
    #: names the number. Left out otherwise, so an older image still reads the order.
    secret_project: str | None = None
    #: The gateway's runtime address when the API key is the run's gateway key.
    # Review (PR 1614), shown harmless: an image older than this field rejects a routed
    # order (`extra="forbid"`), so a run in deploy.yml's accepted seconds before the
    # job's image moves fails loudly; it never sends the gateway key to the provider.
    gateway_base_url: str | None = None
    #: The roles after the first, each with its own route; empty for a one-role plugin,
    #: whose order is then written without this field.
    roles: tuple[RoleRoute, ...] = ()


class PluginResult(BaseModel):
    """The container's report back: exit code, report layer, usage, error tail."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exit_code: int
    #: The report's layer manifest digest; None when the CLI failed.
    report: str | None = None
    usage: dict[str, int] | None = None
    error: str | None = None
    #: What the plugin's `after` step reported; None when it has none or failed.
    outcome: dict[str, Any] | None = None


def ordered_plugin(order: PluginOrder, root: Path) -> Plugin:
    """The plugin *order* names, refused when this image ships another version of it
    than the one that staged the run."""
    found = plugin(order.plugin, root)
    if found.version != order.version:
        raise SystemExit(
            f"{order.plugin} {order.version} staged this run; this image ships"
            f" {found.version}, so launch it again"
        )
    return found


def run_files(analysis_id: UUID) -> str:
    """The CAS bucket's named-object prefix holding everything a run kept."""
    return f"plugin-runs/{analysis_id}/"


def result_name(analysis_id: UUID) -> str:
    """Where a run's `PluginResult` is written in the CAS bucket's named objects."""
    return f"{run_files(analysis_id)}result.json"


def trace_name(analysis_id: UUID, path: str) -> str:
    """Where one of a run's trace files is kept, beside its result."""
    return f"{run_files(analysis_id)}traces/{path}"


class TraceStore(Protocol):
    """The part of a named store that keeps a run's traces."""

    def open_write(self, name: str) -> IO[str]:
        """A text writer streaming to *name*; closing it finishes the object."""
        ...


#: The token columns are BIGINT; a count past this is no count, and is dropped.
MAX_TOKEN_COUNT = 2**63 - 1


def parse_usage(
    events: Path, *, identity: tuple[int, int] | None = None
) -> dict[str, int] | None:
    """Sum terminal tokens across cleared sessions without double-counting repeats.
    Return None for absent usage or a total that overflows the column."""
    totals: dict[str, int] = {}
    agy_sealed: list[dict[str, int]] = []
    agy_named: dict[str, dict[str, int]] = {}
    agy_active_id: str | None = None
    agy_anon: dict[str, int] = {}
    claude_named: dict[str, dict[str, int]] = {}
    for line in event_lines(events, identity):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue  # banners and warnings are plain text
        if not isinstance(event, dict):
            continue
        if event.get("event") == "init":
            if agy_anon:
                agy_sealed.append(agy_anon)
                agy_anon = {}
            raw_cid = event.get("conversation_id")
            agy_active_id = raw_cid if isinstance(raw_cid, str) and raw_cid else None
            continue
        if event.get("event") == "result":
            result = event.get("result")
            native = result.get("usage", {}) if isinstance(result, dict) else {}
            counters = agy_counters(native) if isinstance(native, dict) else {}
            if not counters:
                continue
            raw_cid = (
                result.get("conversation_id") if isinstance(result, dict) else None
            )
            cid = raw_cid if isinstance(raw_cid, str) and raw_cid else agy_active_id
            if cid is not None:
                if agy_anon:
                    agy_sealed.append(agy_anon)
                    agy_anon = {}
                entry = agy_named.setdefault(cid, {})
                for key, value in counters.items():
                    if key not in entry or value >= entry[key]:
                        entry[key] = value
            else:
                if any(
                    key in agy_anon and value < agy_anon[key]
                    for key, value in counters.items()
                ):
                    agy_sealed.append(agy_anon)
                    agy_anon = dict(counters)
                else:
                    agy_anon.update(counters)
            continue
        usage = event.get("usage")
        if event.get("type") not in ("turn.completed", "result") or not isinstance(
            usage, dict
        ):
            continue
        if event.get("type") == "result":
            usage = claude_usage(usage)
            sid = event.get("session_id")
            # Review finding (multi-turn same-session_id sum) shown invalid:
            # `parse_usage` reads only one-shot O_TRUNC role logs where Claude
            # repeats cumulative `result` totals (`ClaudeConversation` bypasses it).
            if isinstance(sid, str) and sid:
                prev = claude_named.get(sid)
                new_sum = sum(
                    v
                    for v in usage.values()
                    if isinstance(v, int) and not isinstance(v, bool) and v >= 0
                )
                prev_sum = sum(prev.values()) if prev is not None else -1
                if new_sum >= prev_sum:
                    claude_named[sid] = {
                        k: v
                        for k, v in usage.items()
                        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
                    }
                continue
        for key, value in usage.items():
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                totals[key] = totals.get(key, 0) + value
    for session_usage in claude_named.values():
        for key, value in session_usage.items():
            totals[key] = totals.get(key, 0) + value
    for counters in (
        *agy_sealed,
        *agy_named.values(),
        *([agy_anon] if agy_anon else []),
    ):
        for key, value in agy_usage(counters).items():
            totals[key] = totals.get(key, 0) + value
    if any(total > MAX_TOKEN_COUNT for total in totals.values()):
        return None  # usage the columns cannot hold is lost, never the report
    return totals or None


def last_message(
    events: Path, material: Sequence[str] = (), *, harness: str | None = None
) -> str | None:
    """The agent's last message, or the CLI's last error, from a JSONL stream read line
    by line and cut to `ERROR_TAIL_BYTES`; None when it has neither."""
    said: str | None = None
    for line in event_lines(events):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
        elif event.get("type") == "result":
            text = claude_result_text(event)
        elif event.get("event") == "result":
            result = event.get("result")
            if not isinstance(result, dict):
                continue
            text = result.get("error") or result.get("response")
        elif event.get("type") == "error":
            text = event.get("message")
        elif event.get("type") == "turn.failed":
            error = event.get("error")
            text = error.get("message") if isinstance(error, dict) else None
        else:
            continue
        if isinstance(text, str) and text.strip():
            said = text.strip()
    if said is None and harness is not None:
        said = _projected_message(events, harness)
    if said is None:
        return None
    data = said.encode()
    if _holds_credential([data], material):
        return WITHHELD
    return _cut(data[-ERROR_TAIL_BYTES:], whole=len(data) <= ERROR_TAIL_BYTES)


def _projected_message(events: Path, harness: str) -> str | None:
    """For a stream `last_message` finds no message in (grok's text chunks), the last
    agent message the harness's live projector makes of it; None without a projector."""
    projector = incremental_projector_for(harness)
    if projector is None:
        return None

    def steps() -> Iterator[dict[str, Any]]:
        """Each step the projector makes, the ones the stream's end flushes last."""
        for line in event_lines(events):
            yield from projector.feed_line(line)
        yield from projector.feed([], finalize=True).steps

    said = None
    for step in steps():
        text = step.get("message")
        if (
            step.get("source") == "agent"
            and not step.get("tool_calls")
            and isinstance(text, str)
            and text.strip()
        ):
            said = text.strip()
    return said


#: Shown in place of a CLI's words that hold a credential shape anywhere.
WITHHELD = "the plugin's CLI output looked like it held a credential; it is not shown"


def _holds_credential(chunks: Iterable[bytes], material: Sequence[str] = ()) -> bool:
    """Whether the whole text, not only the kept tail, holds a credential shape or one
    of the run's own credential values (*material*)."""
    platform = platform_key(DEFAULT_KEY_PREFIX)
    if material:
        literal = (re.escape(value) for value in material)
        platform = re.compile("|".join([platform.pattern, *literal]))
    scan = LeakScan("plugin-error", platform)
    for chunk in chunks:
        scan.feed(chunk)
    return scan.close()


def _cut(data: bytes, *, whole: bool) -> str:
    """The text of *data*; when it is not *whole*, without the token the cut went
    through, so a key split there leaves no fragment the credential check misses."""
    text = data.decode("utf-8", errors="replace")
    if not whole:
        parts = text.split(None, 1)
        text = parts[1] if len(parts) == 2 else ""
    return text.strip()


def _tail(path: Path, material: Sequence[str] = ()) -> str:
    """The last `ERROR_TAIL_BYTES` of *path*, read from the end, once the whole file
    is checked for a credential."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if _holds_credential(iter(lambda: handle.read(1024 * 1024), b""), material):
            return WITHHELD
        handle.seek(max(0, size - ERROR_TAIL_BYTES))
        return _cut(handle.read(), whole=size <= ERROR_TAIL_BYTES)


class ReportTooLarge(ValueError):
    """The report passed what an analysis holds; nothing of it was uploaded."""


class ReportWithheld(ValueError):
    """A report file holds one of the run's credential values; nothing was uploaded."""


def credential_material(secret: str, *, signin: bool) -> tuple[str, ...]:
    """The values a run's report and error must not hold: an API key whole, or each
    token and key in a sign-in, which may match no known credential shape."""
    if not signin:
        return (secret,)
    try:
        parsed = json.loads(secret)
    except ValueError:
        return (secret,)
    return tuple(_token_strings(parsed)) or (secret,)


def _token_strings(value: object, key: str = "") -> Iterable[str]:
    """Every string under a key ending in `token` or `key`, at any depth of *value*."""
    if isinstance(value, dict):
        for name, inner in value.items():
            yield from _token_strings(inner, str(name))
    elif isinstance(value, list):
        for inner in value:
            yield from _token_strings(inner, key)
    elif (
        isinstance(value, str)
        and len(value) >= 6
        and key.lower().endswith(("token", "key"))
    ):
        yield value


def _scan_and_hash(
    handle: IO[bytes], material: Sequence[str], limit: int
) -> tuple[str, int]:
    """Stream-hash *handle* up to *limit* bytes, refusing any *material* value."""
    pattern = (
        re.compile(b"|".join(re.escape(value.encode()) for value in material))
        if material
        else None
    )
    overlap = max((len(value.encode()) for value in material), default=0)
    digest = hashlib.sha256()
    size = 0
    tail = b""
    while True:
        chunk = handle.read(min(1024 * 1024, limit - size + 1))
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise ReportTooLarge(
                "a report file is past the "
                f"{limit // (1024 * 1024)} MiB "
                "a reader can open"
            )
        if pattern is not None:
            window = tail + chunk
            if pattern.search(window):
                raise ReportWithheld(
                    "a report file held the run's credential; none was filed"
                )
            tail = window[-overlap:] if overlap else b""
        digest.update(chunk)
    return digest.hexdigest(), size


def report_folders(paths: Iterable[str]) -> set[str]:
    """Every folder above *paths*; each is its own entry in a report's manifest."""
    return {
        str(parent)
        for path in paths
        for parent in PurePosixPath(path).parents
        if str(parent) != "."
    }


def report_file_limit(path: str) -> int:
    """The shared publishing and read limit for a report artifact."""
    return REPORT_FILE_LIMITS.get(path, MAX_REPORT_FILE_BYTES)


def _report_files(
    found: Plugin, out: Path, material: Sequence[str] = ()
) -> list[LayerEntry]:
    """The files *found* records from *out*, refused past the report caps or holding a
    *material* value before any file is hashed or uploaded."""
    files: list[LayerEntry] = []
    folders: set[str] = set()
    for path in sorted(out.rglob("*")):  # never descends a linked folder
        relative = path.relative_to(out).as_posix()
        if not found.records(relative):
            continue
        stream = open_plain_file(out, path)
        if stream is None:
            continue
        limit = report_file_limit(relative)
        with stream:
            if os.fstat(stream.fileno()).st_size > limit:
                # No path in the message: an agent-chosen name can be key-shaped.
                raise ReportTooLarge(
                    "a report file is past the "
                    f"{limit // (1024 * 1024)} MiB "
                    "a reader can open"
                )
            # No report-specific count: every bundle's entry limit, folders included.
            folders |= report_folders([relative])
            if len(files) + 1 + len(folders) > MAX_BUNDLE_ENTRIES:
                raise ReportTooLarge(
                    f"the report holds more than {MAX_BUNDLE_ENTRIES} entries"
                )
            # A file's name is shown to readers as well as its bytes.
            if material and any(value in relative for value in material):
                raise ReportWithheld(
                    "a report file held the run's credential; none was filed"
                )
            hexdigest, size = _scan_and_hash(stream, material, limit)
        files.append(
            LayerEntry(relative, f"sha256:{hexdigest}", size, mode=REGULAR_MODE)
        )
    return files


async def upload_report(
    found: Plugin,
    out: Path,
    storage: ObjectStorage,
    material: Sequence[str] = (),
) -> list[LayerEntry]:
    """The files *found* records from *out*, each uploaded; none when there are none or
    (`ReportWithheld`) when one holds a *material* value."""
    # Review note: no race here. `sandbox do` deletes the sandbox when its command
    # exits, so nothing the agent ran still writes this tree; `put_file` checks digests.
    files = _report_files(found, out, material)
    if files:
        _report_manifest(files)  # refused before any upload, as filing would refuse it
    for entry in files:
        assert entry.digest is not None
        await storage.put_file(out / entry.path, expected_digest=entry.digest)
    return files


def _report_manifest(files: Sequence[LayerEntry]) -> bytes:
    """The layer manifest of *files* and their folders, refused past what a reader
    opens."""
    folders = report_folders(entry.path for entry in files)
    if len(files) + len(folders) > MAX_BUNDLE_ENTRIES:
        raise ReportTooLarge(f"the report holds more than {MAX_BUNDLE_ENTRIES} entries")
    entries = [*files, *(LayerEntry(folder, directory=True) for folder in folders)]
    body = encode_layer_manifest(sorted(entries, key=lambda entry: entry.path))
    # Filing refuses the same manifest, so nothing is uploaded for one it would.
    if len(body) > MAX_REPORT_MANIFEST_BYTES:
        raise ReportTooLarge("the report's manifest is past the 16 MiB a reader opens")
    return body


async def store_manifest(
    files: Sequence[LayerEntry], storage: ObjectStorage
) -> str | None:
    """The uploaded *files* stored as one layer; None when there are none."""
    if not files:
        return None
    manifest = await storage.put_bytes(
        _report_manifest(files), content_type=CONTENT_TYPE
    )
    return manifest.digest


async def store_report(
    found: Plugin,
    out: Path,
    storage: ObjectStorage,
    material: Sequence[str] = (),
) -> str | None:
    """The files *found* records from *out*, stored as one layer; None when none or when
    one holds a *material* value (`ReportWithheld`)."""
    return await store_manifest(
        await upload_report(found, out, storage, material), storage
    )


@dataclass(frozen=True, slots=True)
class _TraceFile:
    """One checked trace file: kept display name, filesystem root, path and inode."""

    name: str
    root: Path
    path: Path
    identity: tuple[int, int]


def _trace_files(home: Path, logs: Path, globs: Sequence[str]) -> list[_TraceFile]:
    """Each trace file, its display name, root, path and identity (device, inode):
    the CLI's own output from *logs*, then each link-free file a row's glob names."""
    candidates: list[tuple[Path, str, Path]] = [
        (logs, f"cli/{path.name}", path) for path in sorted(logs.iterdir())
    ]
    for pattern in globs:
        candidates.extend(
            (home, f"home/{path.relative_to(home).as_posix()}", path)
            for path in sorted(home.glob(pattern))
        )
    files: list[_TraceFile] = []
    for root, name, path in candidates:
        try:
            stream = open_plain_file(root, path)
            if stream is None:
                continue
            with stream:
                info = os.fstat(stream.fileno())
        except OSError:
            continue
        files.append(_TraceFile(name, root, path, (info.st_dev, info.st_ino)))
    return files


def mask_native(
    source: Path,
    target: IO[str],
    material: Sequence[str],
    *,
    identity: tuple[int, int] | None = None,
    directory: Path | None = None,
    stream: IO[bytes] | None = None,
) -> None:
    """Keep text traces masked and encode supported SQLite state without corruption."""
    if source.suffix == ".db":
        from ge_core.agy_checkpoint import masked_database

        masked_database(
            source,
            target,
            lambda text: _masked(text, material),
            identity=identity,
            directory=directory,
        )
    elif stream is not None:
        text = io.TextIOWrapper(stream, encoding="utf-8", errors="replace")
        try:
            _mask_stream(text, target, material)
        finally:
            text.detach()
    else:
        with source.open(encoding="utf-8", errors="replace") as opened:
            _mask_stream(opened, target, material)


#: How much of a trace is read at a time, and the longest line masked whole.
TRACE_CHUNK = 1024 * 1024
TRACE_HOLD = 16 * 1024 * 1024
#: Where a line past the hold is cut, before any shape match or keyed value it splits.
_CUTS = ' \t",;'
#: A key block's first and last markers; the private-key shape needs both in one piece.
_KEY_BEGIN, _KEY_END = "-----BEGIN", "-----END"


def _keep_trajectory(
    analysis_id: UUID,
    name: str,
    converted: Converted | None,
    material: Sequence[str],
    store: TraceStore,
) -> int:
    """Keep the session's masked ATIF, made before the result, or a failure receipt."""
    try:
        if converted is None or converted.trajectory is None:
            raise ValueError(converted.error if converted else "not converted")
        with store.open_write(
            trace_name(analysis_id, f"{name}.trajectory.json")
        ) as target:
            mask_trajectory(converted.trajectory, target, material)
        return 1
    except Exception as exc:
        logger.warning("trajectory of %s not kept: %s", name, type(exc).__name__)
        error = converted.error if converted and converted.error else None
        try:
            with store.open_write(
                trace_name(analysis_id, f"{name}.atif-status.json")
            ) as target:
                target.write(
                    json.dumps(
                        {"status": "failed", "error": error or type(exc).__name__}
                    )
                )
            return 1
        except Exception:
            logger.warning("ATIF status receipt could not be retained")
            return 0


def _clear_cut(text: str, cut: int, material: Sequence[str]) -> int:
    """*cut* moved back until none of the run's own values spans it, or the whole text
    when values run back to its start, so a forced cut never splits one of them."""
    moved = True
    while moved and cut >= 0:
        moved = False
        for value in material:
            start = text.rfind(value, max(0, cut - len(value) + 1), cut + len(value))
            if 0 <= start <= cut < start + len(value) - 1:
                cut, moved = start - 1, True
    return cut if cut >= 0 else len(text) - 1


def _unsplit_cut(
    text: str, cut: int, material: Sequence[str], longest: int | None = None
) -> int:
    """*cut* moved back until it splits no run value, or shape match or keyed value
    shorter than *longest*; -1 when one of them runs from the start."""
    while (held := before_open_match(text, cut + 1, longest) - 1) >= 0:
        moved = _clear_cut(text, held, material)
        if moved == held:
            return held
        if moved > held:
            return -1  # `_clear_cut` found values back to the start
        cut = moved
    return -1


class _StreamMaskBuffer:
    """Hold streaming text until a safe credential-masking cut (newline, closed key
    block, or an unsplit cut past `TRACE_HOLD`) and emit masked pieces."""

    def __init__(self, mask: Callable[[str, Sequence[str]], str]) -> None:
        """Initialize the masker with *mask* and an empty hold buffer."""
        self._mask = mask
        self._carry = ""
        # A held carry is looked at again at a newline or once it grew by the hold.
        self._wait = 0

    def feed(self, piece: str, material: Sequence[str]) -> str:
        """Accept *piece* and return whatever masked prefix is now safe to emit."""
        if not piece:
            return ""
        text = self._carry + piece
        if len(text) < self._wait and "\n" not in piece:
            self._carry = text
            return ""
        cut = text.rfind("\n")
        begin = text.rfind(_KEY_BEGIN)
        end = text.find(_KEY_END, begin) if begin >= 0 else -1
        if begin >= 0 and (end < 0 or text.find("\n", end) < 0):
            cut = min(cut, text.rfind("\n", 0, begin))  # a key block is masked whole
        # Every read without a newline checks the hold below, so a line that ends in one
        # was already cut within it (Codex, PR 883, shown invalid): a carry passes
        # TRACE_HOLD + TRACE_CHUNK only by a shape match or keyed value still open.
        if cut < 0:
            # A newline that cut nothing does not end a held wait.
            if len(text) < max(TRACE_HOLD, self._wait):
                self._carry = text  # a shape can span spaces and quotes: mask whole
                return ""
            # Hold back a value's length, so one running into the next read stays, and
            # any shape match or keyed value the cut splits, a key block included.
            longest = max((len(value) for value in material), default=1)
            cut = max(text.rfind(mark, 0, len(text) - longest + 1) for mark in _CUTS)
            if cut < 0:
                cut = len(text) - longest
            unsplit = _unsplit_cut(text, cut, material)
            if unsplit < 0 and len(text) >= 2 * TRACE_HOLD:
                # A match open a full hold past its start is no credential, so only it
                # is cut through (principal, 2026-11-21, PR 2519).
                unsplit = _unsplit_cut(text, cut, material, longest=TRACE_HOLD)
            if unsplit < 0:
                self._carry = (
                    text  # one value, shape match or keyed value runs from the start
                )
                self._wait = len(text) + TRACE_HOLD
                return ""
            cut = unsplit
        out = self._mask(text[: cut + 1], material)
        self._carry = text[cut + 1 :]
        self._wait = 0
        return out

    def flush(self, material: Sequence[str]) -> str:
        """Mask and emit any remaining buffered text at end of stream."""
        if not self._carry:
            return ""
        out = self._mask(self._carry, material)
        self._carry = ""
        self._wait = 0
        return out


def _mask_stream(source: IO[str], target: IO[str], material: Sequence[str]) -> None:
    """Copy *source* to *target* masked a line at a time, holding `TRACE_HOLD`: only a
    longer line is cut, never inside a run value, shape match or keyed value."""
    buffer = _StreamMaskBuffer(_masked)
    for piece in iter(lambda: source.read(TRACE_CHUNK), ""):
        if masked := buffer.feed(piece, material):
            target.write(masked)
    if masked := buffer.flush(material):
        target.write(masked)


@dataclass(frozen=True)
class Converted:
    """One session as Harbor's agent read it: its ATIF file (None when it wrote none),
    the token counts it found, and the failure's type name when conversion raised."""

    trajectory: Path | None
    input: int | None = None
    cached: int | None = None
    output: int | None = None
    error: str | None = None
    #: A run stream's identity when its counts are shared by multiple session ATIFs.
    usage_source: tuple[int, int] | None = None


def _link_siblings(trace: Path, run: PluginRun, logs: Path) -> None:
    """Copy each file the row names beside *trace* into *logs*, as the trace is copied.

    The agent wrote them, so a link, or a file past the ATIF bounds, is left out: the
    conversion goes on without it, as Harbor's own agent does when a file is absent.
    """
    for name in run.harbor_siblings:
        sibling = trace.parent / name
        try:
            stream = open_plain_file(trace.parent, sibling)
            if stream is None:
                continue
            with stream:
                data = atif_bytes_from_stream(stream)
        except (AtifLimitExceeded, ValueError, OSError) as exc:
            logger.warning("trace sibling %s left out: %s", name, type(exc).__name__)
            continue
        (logs / name).write_bytes(data)


def harbor_conversion(
    path: Path,
    identity: tuple[int, int],
    *,
    run: PluginRun,
    model: str,
    scratch: Path,
    events: Path | None = None,
    project: Path | None = None,
) -> Converted | None:
    """What Harbor's agent reads from a selected trace; None when its row selects none.
    *project* is the folder a runner row ran, which Harbor's agent is built over.
    The caller removes a returned trajectory's folder; any other is gone here."""
    from harbor.agents.factory import AgentFactory
    from harbor.models.agent.context import AgentContext
    from harbor.models.agent.name import AgentName

    if run.harbor_agent is None or (
        run.harbor_source and path.name != run.harbor_source
    ):
        return None
    logs = Path(tempfile.mkdtemp(prefix="harbor-", dir=scratch))
    usage_source = None
    limited_events = None
    try:
        linked = logs / run.harbor_logs / (run.harbor_filename or path.name)
        linked.parent.mkdir(parents=True, exist_ok=True)
        linked.write_bytes(atif_bytes(path, identity))
        _link_siblings(path, run, linked.parent)
        if events is not None and run.harbor_stream:
            event_stream = open_plain_file(events.parent, events)
            if event_stream is not None:
                with event_stream:
                    stream_info = os.fstat(event_stream.fileno())
                    usage_source = (stream_info.st_dev, stream_info.st_ino)
                    try:
                        stream_data = atif_bytes_from_stream(event_stream)
                    except AtifLimitExceeded:
                        limited_events = events
                    else:
                        (logs / run.harbor_stream).write_bytes(stream_data)
        made = AgentFactory.get_agent_class(AgentName(run.harbor_agent))(
            logs_dir=logs,
            model_name=model,
            **({} if project is None else {"project_path": project}),
        )
        context = AgentContext()
        made.populate_context_post_run(context)
        counts = (
            context.n_input_tokens,
            context.n_cache_tokens,
            context.n_output_tokens,
        )
        out = logs / "trajectory.json"
        if out.is_file():
            if limited_events is not None and counts == (None, None, None):
                # A valid transcript may depend entirely on the omitted run stream;
                # use its bounded terminal counters without mixing partial counts.
                usage = parse_usage(limited_events, identity=usage_source) or {}
                counts = (
                    usage.get("input_tokens"),
                    usage.get("cached_input_tokens"),
                    usage.get("output_tokens"),
                )
            return Converted(out, *counts, usage_source=usage_source)
    except BaseException:
        shutil.rmtree(logs, ignore_errors=True)
        raise
    shutil.rmtree(logs, ignore_errors=True)
    return Converted(None, *counts, usage_source=usage_source)


def harbor_trajectory(
    path: Path,
    identity: tuple[int, int],
    *,
    agent: str,
    place: str,
    model: str,
    scratch: Path,
) -> Path | None:
    """The ATIF trajectory `harbor_conversion` makes of one trace file; None when Harbor
    writes none. The caller removes a returned one's folder."""
    converted = harbor_conversion(
        path,
        identity,
        run=PluginRun(skills_dir="", argv=(), harbor_agent=agent, harbor_logs=place),
        model=model,
        scratch=scratch,
    )
    return converted.trajectory if converted is not None else None


def convert_traces(
    home: Path,
    logs: Path,
    globs: Sequence[str],
    convert: Callable[[Path, tuple[int, int]], Converted | None],
    conversions: dict[tuple[int, int], Converted] | None = None,
) -> dict[tuple[int, int], Converted]:
    """Each HOME session file converted once into *conversions* by identity, so a caller
    cancelled midway still holds what to remove; a raise is kept as its type name."""
    conversions = {} if conversions is None else conversions
    try:
        files = _trace_files(home, logs, globs)
    except Exception as exc:
        # Traces never fail a run: with no sessions read, usage falls back to stdout.
        logger.warning("sessions not listed: %s", type(exc).__name__)
        return conversions
    for entry in files:
        if not entry.name.startswith("home/") or entry.identity in conversions:
            continue  # the CLI's own output, or a hard link to a converted file
        try:
            converted = convert(entry.path, entry.identity)
            if converted is not None:
                conversions[entry.identity] = converted
        except Exception as exc:
            logger.warning(
                "session %s not converted: %s", entry.name, type(exc).__name__
            )
            conversions[entry.identity] = Converted(None, error=type(exc).__name__)
    return conversions


def session_usage(
    conversions: Mapping[tuple[int, int], Converted],
) -> dict[str, int] | None:
    """Sum session usage, counting a shared run stream once; None when there are none,
    one failed or lacks a count, or a total overflows the column."""
    found = list(conversions.values())
    if not found or any(
        c.error is not None or None in (c.input, c.cached, c.output) for c in found
    ):
        return None
    sources: set[tuple[int, int]] = set()
    counted = []
    for converted in found:
        if converted.usage_source is not None:
            if converted.usage_source in sources:
                continue
            sources.add(converted.usage_source)
        counted.append(converted)
    totals = {
        "input_tokens": sum(c.input or 0 for c in counted),
        "cached_input_tokens": sum(c.cached or 0 for c in counted),
        "output_tokens": sum(c.output or 0 for c in counted),
    }
    if any(total > MAX_TOKEN_COUNT for total in totals.values()):
        return None  # usage the columns cannot hold is lost, never the report
    return totals


async def store_traces(
    analysis_id: UUID,
    *,
    home: Path,
    logs: Path,
    globs: Sequence[str],
    material: Sequence[str],
    store: TraceStore,
    conversions: Mapping[tuple[int, int], Converted] | None = None,
    prefix: str = "",
) -> int:
    """Keep every trace file of a run under *prefix*, masked in bounded pieces, whole,
    and beside each HOME trace its trajectory from *conversions*; how many were kept."""
    kept = 0
    used: set[str] = set()
    seen: set[tuple[int, int]] = set()
    for index, entry in enumerate(_trace_files(home, logs, globs)):
        if entry.identity in seen:
            continue  # a hard link to a file already kept
        seen.add(entry.identity)
        safe = _masked(entry.name, material)  # the agent names the files it writes
        # A masked name, or one already taken, gets the file's index until it is unique.
        name = safe if safe == entry.name else f"{safe}.{index}"
        while name in used:
            name = f"{name}.{index}"
        used.add(name)
        try:
            # Review (2026-10-12), shown invalid: the file opened must be the inode
            # checked under HOME, and the sandbox sees only HOME, so no outside file
            # can be linked in. A trace the agent spoils is skipped, never the run's
            # failure: the principal's rule that traces never fail a run.
            raw = open_plain_file(entry.root, entry.path)
            if raw is None:
                raise ValueError("not the file that was checked")
            with raw:
                opened = os.fstat(raw.fileno())
                if (opened.st_dev, opened.st_ino) != entry.identity:
                    raise ValueError("not the file that was checked")
                # Masked straight into the upload: no second copy in the job's memory.
                # Review (PR 883), edge case: a stream failing midway leaves its masked
                # object cut short (logged below); the job's account may only create,
                # by the principal's choice, so it cannot delete it.
                with store.open_write(
                    trace_name(analysis_id, f"{prefix}{name}")
                ) as target:
                    mask_native(
                        entry.path,
                        target,
                        material,
                        identity=entry.identity,
                        directory=logs.parent,
                        stream=raw,
                    )
            kept += 1
        except Exception as exc:
            logger.warning("trace %s not kept: %s", name, type(exc).__name__)
            continue
        if (
            conversions is not None
            and entry.identity in conversions
            and name.startswith("home/")
        ):
            kept += _keep_trajectory(
                analysis_id,
                f"{prefix}{name}",
                conversions.get(entry.identity),
                material,
                store,
            )
    return kept


#: How long a plugin's own completeness check may run once the agent has exited.
CHECK_TIMEOUT_SEC = 600
#: Kept beyond the agent's own timeout for the check, the report upload and the result.
FINISH_RESERVE_SEC = CHECK_TIMEOUT_SEC + 900
#: Reading and scrubbing the inputs, the hour the worker's staging step was allowed.
#: Review (#1320), shown invalid: a run with a check stages twice, and this holds 30
#: minutes a pass; the largest selection took 136 s a pass, from a laptop.
STAGE_RESERVE_SEC = 3600


def execution_timeout(found: Plugin) -> int:
    """The Cloud Run execution's timeout: each role's agent, plus staging, finishing."""
    agents = found.manifest.agent_timeout_sec * len(found.role_names)
    return agents + STAGE_RESERVE_SEC + FINISH_RESERVE_SEC


def staged_input_digest(path: Path, max_bytes: int) -> str:
    """Capture a declared staged input's bounded identity before the analyst starts."""
    digest = hashlib.sha256()
    remaining = max_bytes
    with path.open("rb") as source:
        while chunk := source.read(min(1024 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("declared integrity input exceeds its byte limit")
            digest.update(chunk)
    return digest.hexdigest()


def _staged_input(
    skill: tuple[str, str], found: Plugin
) -> Callable[[LayerEntry], bool]:
    """Whether an overlay entry is one of the inputs staged with *skill*."""
    folder = f"{skill[1]}/{found.inputs.folder}"
    return lambda entry: entry.path == folder or entry.path.startswith(f"{folder}/")


async def stage_inputs(
    storage: ObjectStorage, skill: tuple[str, str], found: Plugin, home: Path
) -> Path:
    """Materialise *skill*'s staged inputs at `home/<inputs folder>`, outside every
    CLI's skill folder (codex scans and watches its own recursively); returns it."""
    target = home / found.inputs.folder
    staging = Path(tempfile.mkdtemp(prefix="ge-plugin-inputs-", dir=home))
    try:
        await storage.materialise_dir(
            skill[0], staging, select=_staged_input(skill, found)
        )
        staged = staging / skill[1] / found.inputs.folder
        # Review (PR 1234), shown unreachable: every shipped plugin stages `inputs`
        # and reports elsewhere, and HOME's only own entry is `tmp`, so no manifest
        # clashes; one that did fails its first run here or at `out.mkdir()`.
        if staged.is_dir():
            staged.rename(target)
    finally:
        shutil.rmtree(staging)
    await stage_run_files(storage, target)
    return target


async def stage_run_files(storage: ObjectStorage, inputs: Path) -> None:
    """Scrub each run file the worker listed into *inputs*, in this trusted parent
    before any agent starts, so the sandbox only ever sees scrubbed bytes."""
    listed = inputs / RUN_FILES_LIST
    if not listed.is_file():
        return
    # Review (#1320), shown invalid: `materialise_dir`'s 256 GiB bound cannot fire
    # before this 8 GiB job runs out of memory, so it would not change how a run ends.
    entries = decode_layer_manifest(listed.read_bytes())
    listed.unlink()
    started = time.monotonic()
    await asyncio.to_thread(_place_run_files, storage, entries, inputs)
    logger.info(
        "staged %d run files in %.0f s", len(entries), time.monotonic() - started
    )


def _place_run_files(
    storage: ObjectStorage, entries: Sequence[LayerEntry], inputs: Path
) -> None:
    """Every listed file, `STAGE_CONCURRENCY` at a time; a failure stops the rest."""
    with ThreadPoolExecutor(STAGE_CONCURRENCY) as pool:
        placing = [
            pool.submit(_place_run_file, storage, entry, inputs) for entry in entries
        ]
        try:
            for placed in as_completed(placing):
                placed.result()
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


def _place_run_file(storage: ObjectStorage, entry: LayerEntry, inputs: Path) -> None:
    """One stored file, read once and scrubbed as a download serves it, at its listed
    path; one the route refuses is left out, as the fetch reports it. Blocking."""
    assert entry.digest is not None and entry.size is not None
    raw = storage.open_reader(entry.digest, expected_size=entry.size)
    with io.BufferedReader(cast(Any, raw), buffer_size=READ_BYTES) as reader:
        chunks = scrubbed_run_file(reader, entry.path, entry.size)
        if chunks is None:
            return
        output = inputs.joinpath(*entry.path.split("/"))
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("wb") as sink:
            sink.writelines(chunks)


# These helpers share report filtering and the executor’s sandbox cleanup lifecycle;
# keeping them together avoids a second owner for publication and cancellation rules.
def copy_check_report(
    found: Plugin, source: Path, destination: Path, material: Sequence[str]
) -> None:
    """Copy bounded report bytes into an isolated tree without carrying links."""
    destination.mkdir()
    for entry in _report_files(found, source, material):
        target = destination / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        with (
            os.fdopen(os.open(source / entry.path, flags), "rb") as incoming,
            target.open("xb") as outgoing,
        ):
            if not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                raise ReportWithheld("report changed during trusted copy")
            assert entry.size is not None
            remaining = entry.size
            while remaining:
                chunk = incoming.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ReportWithheld("report changed during trusted copy")
                outgoing.write(chunk)
                remaining -= len(chunk)
            if incoming.read(1):
                raise ReportWithheld("report changed during trusted copy")
        if file_entry(entry.path, target).digest != entry.digest:
            raise ReportWithheld("report changed during trusted copy")


async def _revised_prose(
    storage: ObjectStorage, skill: tuple[str, str], found: Plugin, fresh: Path
) -> None:
    """Lay the run's stored copies of the editable prose over *fresh*: a Prompts
    revision changes only those, so the check reads what the agent ran, code as is."""
    editable = {f"{skill[1]}/{path}" for path in found.skill.editable}
    if not editable:
        return
    staging = Path(tempfile.mkdtemp(prefix="ge-plugin-revision-", dir=fresh.parent))
    try:
        await storage.materialise_dir(
            skill[0],
            staging,
            select=lambda entry: entry.path in editable and entry.link is None,
        )
        for path in found.skill.editable:
            if (revised := staging / skill[1] / path).is_file():
                shutil.copyfile(revised, fresh / path)
    finally:
        shutil.rmtree(staging)


async def final_check(
    found: Plugin,
    *,
    storage: ObjectStorage,
    skill: tuple[str, str],
    home: Path,
    out: Path,
    env: dict[str, str],
    launcher: Launcher,
    logs: Path,
    material: Sequence[str] = (),
    input_digest: str | None = None,
    preparation_fields: dict[str, str] | None = None,
) -> str | None:
    """Why the plugin's own check refuses the report, or None when it passes or there
    is none; run sandboxed without egress, from a fresh copy of the skill."""
    if not found.report.check:
        return (
            "declared input integrity requires a final check" if input_digest else None
        )
    # The agent could edit the skill it ran; the check runs this image's untouched copy
    # of the skill and the run's stored prose, without the staged inputs (gigabytes).
    deadline = asyncio.get_running_loop().time() + CHECK_TIMEOUT_SEC
    fresh = Path(tempfile.mkdtemp(prefix="ge-plugin-check-", dir=home)) / skill[1]
    copy_skill(found, fresh)
    await _revised_prose(storage, skill, found, fresh)
    fields = {"skill_dir": str(fresh), "out": str(out), **(preparation_fields or {})}
    if found.report.prepare_check:
        preparation = [part.format(**fields) for part in found.report.prepare_check]
        with (logs / "prepare.txt").open("wb") as output:
            launch = sandboxed(
                preparation, home=home, env=env, launcher=launcher, egress=False
            )
            process = await asyncio.create_subprocess_exec(
                *launch,
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                code = await asyncio.wait_for(
                    process.wait(), max(0, deadline - asyncio.get_running_loop().time())
                )
            except asyncio.CancelledError:
                await _stop(process, launch)
                raise
            except TimeoutError:
                await _stop(process, launch)
                return "the plugin's trusted preparation did not finish"
        if code != 0:
            return "the plugin's trusted preparation refused the report"

    argv = [part.format(**fields) for part in found.report.check]
    if input_digest is not None and found.report.input_integrity is not None:
        env = {**env, found.report.input_integrity.environment_variable: input_digest}
    said = logs / "check.txt"
    with said.open("wb") as output:
        launch = sandboxed(argv, home=home, env=env, launcher=launcher, egress=False)
        process = await asyncio.create_subprocess_exec(
            *launch,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            code = await asyncio.wait_for(
                process.wait(), max(0, deadline - asyncio.get_running_loop().time())
            )
        except asyncio.CancelledError:
            await _stop(process, launch)
            raise
        except TimeoutError:
            await _stop(process, launch)
            return "the plugin's final check did not finish"
    if code == 0:
        return None
    return f"the plugin's final check refused the report: {_tail(said, material)}"


def sandboxed(
    argv: list[str],
    *,
    home: Path,
    env: dict[str, str],
    launcher: Launcher,
    egress: bool = True,
) -> list[str]:
    """*argv* as `sandbox do` (or, on the Batch lane, `docker run`) runs it: egress on
    unless *egress* is False, HOME mounted at the same path, and only *env* set."""
    if isinstance(launcher, DockerSandbox):
        return _docker(argv, home=home, env=env, image=launcher.image, egress=egress)
    # Review note: egress does not reach the metadata server. Probed live 2026-10-11 in
    # a gen2 job: from `sandbox do --allow-egress` the token request timed out while the
    # launcher got 200 (.notes/plans/probes/2026-10-11-cloud-run-sandbox-*.json).
    # Review (PR 827), accepted risk: the agent holds the admin's credential with egress
    # while reading launcher-written files; the principal accepted it as TM-30 in
    # okf/architectures/security-threat-model.md until a proxy and metering exist.
    flags = [
        "do",
        *(["--allow-egress"] if egress else []),
        "--mount",
        f"type=bind,source={home},destination={home}",
        "--workdir",
        str(home),
    ]
    for key, value in env.items():
        flags += ["--env", f"{key}={value}"]
    return [str(launcher), *flags, "--", *argv]


def _docker(
    argv: list[str], *, home: Path, env: dict[str, str], image: str, egress: bool
) -> list[str]:
    """*argv* in its own container on the bridge network, where the VM's `DOCKER-USER`
    rule drops the metadata server (`gcp_batch/client.py`), or on none; HOME is a host
    path under `/work`, bound at the same path as `sandbox do` binds it."""
    flags = [
        "docker",
        "run",
        "--rm",
        *(["--init"] if DOCKER_ROLE_INIT else []),
        "--name",
        f"ge-role-{uuid.uuid4().hex[:12]}",
        "--network",
        "bridge" if egress else "none",
        "--mount",
        f"type=bind,source={home},destination={home}",
        "--workdir",
        str(home),
        "--entrypoint",
        argv[0],
    ]
    for key, value in env.items():
        flags += ["--env", f"{key}={value}"]
    return [*flags, image, *argv[1:]]


async def _stop(process: asyncio.subprocess.Process, launch: list[str]) -> None:
    """Kill *process* and wait for it; a `docker run` client's container is killed too,
    since dockerd keeps it running when only the client dies."""
    process.kill()
    await process.wait()
    if launch[:2] == ["docker", "run"] and "--name" in launch:
        name = launch[launch.index("--name") + 1]
        killer = await asyncio.create_subprocess_exec(
            "docker", "kill", name, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await killer.wait()


def _converter(
    run: PluginRun,
    model: str,
    scratch: Path,
    *,
    home: Path | None = None,
    events: Path | None = None,
) -> Callable[[Path, tuple[int, int]], Path | None] | None:
    """Harbor's trajectory converter for *run*'s traces; None if its row names none."""
    conversion = _conversion(run, model, scratch, home=home, events=events)
    if conversion is None:
        return None

    def trajectory(path: Path, identity: tuple[int, int]) -> Path | None:
        """Unwrap a selected session's trajectory from its usage conversion."""
        converted = conversion(path, identity)
        return converted.trajectory if converted is not None else None

    return trajectory


def _conversion(
    run: PluginRun,
    model: str,
    scratch: Path,
    *,
    home: Path | None = None,
    events: Path | None = None,
    project: Path | None = None,
) -> Callable[[Path, tuple[int, int]], Converted | None] | None:
    """Harbor's agent for *run*'s traces, with counts; None when its row names none."""
    if run.harbor_agent is None:
        return None
    return functools.partial(
        harbor_conversion,
        run=run,
        model=model,
        scratch=scratch,
        events=events
        or (home / run.event_trace if home is not None and run.event_trace else None),
        project=project,
    )


# Both runtimes already share credential masking and sandbox setup from this module;
# keeping credential launch setup here preserves that existing boundary.
def plugin_home(
    work: Path, row: PinnedCli, credential: CredentialKind, secret: str
) -> Path:
    """Seed file sign-ins; environment credentials stay in the private launcher."""
    assert row.run is not None
    signin = (
        secret
        if credential is CredentialKind.SIGNIN and not row.run.signin_env
        else None
    )
    return make_home(work, row, signin)


def gateway_channel(run: PluginRun) -> GatewayChannel | None:
    """The gateway channel whose key variable is the one this CLI reads its API key
    from; None for a CLI the gateway cannot reach."""
    if run.proxy_only and run.harbor_agent:
        from ge_core.harbor.provider_support import gateway_channel_for

        return gateway_channel_for(run.harbor_agent)
    return next(
        (
            channel
            for channel in GATEWAY_PROTOCOL_DEFINITIONS.values()
            if run.api_key_env is not None and channel.api_key_env == run.api_key_env
        ),
        None,
    )


def gateway_env(run: PluginRun, *, base_url: str, model: str) -> dict[str, str]:
    """What a gateway-routed run sets beside its key: the gateway's address for the
    CLI's protocol and the row's own settings, with `{model}` filled in."""
    channel = gateway_channel(run)
    if channel is None:
        raise ValueError("This harness cannot reach the gateway")
    values = channel.runtime_env(key="", base_url=base_url)
    values.pop(channel.api_key_env)
    return {
        **values,
        **{
            name: value.replace("{model}", model)
            for name, value in run.gateway_env.items()
        },
    }


def routed_env(
    run: PluginRun, *, credential: CredentialKind, base_url: str | None, model: str
) -> dict[str, str]:
    """The gateway env an order's CLI runs with: none for a sign-in. A sign-in with an
    address, or an API key without one, is refused: only a gateway key crosses."""
    if credential is CredentialKind.API_KEY:
        if base_url is None:
            raise ValueError("an API key runs only through the gateway")
        return gateway_env(run, base_url=base_url, model=model)
    if base_url is not None:
        raise ValueError("a gateway route carries a gateway key")
    return {}


@dataclass(frozen=True)
class Served:
    """A role that never runs on its own (`serves`): its route, its row and its key,
    for the role whose agent calls its model as a subagent."""

    route: RoleRoute
    row: PluginRun
    secret: str


def subagent_env(served: Served, home: Path) -> dict[str, str]:
    """What the served role's agent reads to call *served*'s model: its model, provider
    and gateway address, and the path of its key, written into *home* like a role's."""
    route, channel = served.route, gateway_channel(served.row)
    if (
        route.credential is not CredentialKind.API_KEY
        or route.gateway_base_url is None
        or channel is None
    ):
        raise ValueError(
            f"role {route.role!r} serves a role, so it needs a gateway key"
        )
    prefix = f"GE_SUBAGENT_{route.role.upper().replace('-', '_')}_"
    key_file = home / f".ge-subagent-{route.role}-key"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(key_file, flags, 0o600), "w", encoding="utf-8") as output:
        output.write(served.secret)
    runtime = channel.runtime_env(key="", base_url=route.gateway_base_url)
    return {
        f"{prefix}MODEL": route.model,
        f"{prefix}PROVIDER": channel.harbor_provider,
        f"{prefix}BASE_URL": runtime[channel.base_url_env],
        f"{prefix}API_KEY_FILE": str(key_file),
    }


def _served(
    routes: Sequence[RoleRoute],
    rows: Sequence[PinnedCli],
    specs: Mapping[str, RoleSpec],
    role: str,
    role_secret: Callable[[str], str] | None,
) -> list[Served]:
    """The roles that serve *role* (`serves`), each with its row's run and its key."""
    serving = [
        (route, row)
        for route, row in zip(routes, rows, strict=True)
        if route.role in specs and specs[route.role].serves == role
    ]
    if serving and role_secret is None:
        raise ValueError("this run has no secret for a role's subagent")
    return [
        Served(
            route,
            cast(PluginRun, row.run),
            cast(Callable[[str], str], role_secret)(route.secret_version),
        )
        for route, row in serving
    ]


def graph_project(skill_dir: Path, run: PluginRun) -> Path:
    """The folder a runner row runs: the published include holding the row's project
    file (`skill_layout` nests an include under its name), else the skill folder."""
    held = sorted(skill_dir.glob(f"*/{run.project_file}")) if run.project_file else []
    return held[0].parent if held else skill_dir


def gateway_file_texts(
    run: PluginRun, *, base_url: str | None, model: str = ""
) -> dict[str, str]:
    """The files a gateway-routed run's CLI reads beside its env, by path in its HOME;
    none for a run with no gateway address. They hold the address, never a key."""
    channel = gateway_channel(run)
    if base_url is None or channel is None:
        return {}
    endpoint = channel.endpoint(base_url)
    return {
        relative: text.replace("{base_url}", endpoint).replace(
            "{model}", json.dumps(model, ensure_ascii=False)[1:-1]
        )
        for relative, text in run.gateway_files.items()
    }


def write_gateway_files(
    home: Path, run: PluginRun, *, base_url: str | None, model: str = ""
) -> None:
    """Write `gateway_file_texts` into the run's HOME, each file private to it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for relative, text in gateway_file_texts(
        run, base_url=base_url, model=model
    ).items():
        path = home / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as output:
            output.write(text)


def credential_command(
    argv: list[str],
    *,
    home: Path,
    run: PluginRun,
    credential: CredentialKind,
    secret: str,
) -> list[str]:
    """Expose an API key or subscription token only inside the isolated child."""
    field = run.api_key_env if credential is CredentialKind.API_KEY else run.signin_env
    if field is None:
        if credential is CredentialKind.API_KEY:
            raise ValueError("This harness does not accept API keys")
        return argv
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(
        os.open(home / _KEY_FILE, flags, 0o600), "w", encoding="utf-8"
    ) as output:
        output.write(secret)
    return ["/bin/sh", "-c", _WITH_KEY, field, *argv]


@dataclass(frozen=True)
class _Exited:
    """How a role's CLI ended, and what the run keeps of what it left in its HOME."""

    out: Path
    env: dict[str, str]
    material: tuple[str, ...]
    stdout_path: Path
    stderr_path: Path
    exit_code: int
    timed_out: bool
    usage: dict[str, int] | None
    #: Whether Harbor's agent converts this role's sessions (`conversions` holds them).
    converted: bool


@dataclass
class _Role:
    """A role of the run: its route and row, and the HOME and logs it ran in, which stay
    until the run ends so the step can read its report folder."""

    route: RoleRoute
    row: PinnedCli
    home: Path
    logs: Path
    conversions: dict[tuple[int, int], Converted] = field(default_factory=dict)
    exited: _Exited | None = None
    checked: tempfile.TemporaryDirectory[str] | None = None


@dataclass(frozen=True)
class _Finished:
    """A role's result once its CLI exited: its exit code, why it failed if it did, and
    the report files it uploaded."""

    exit_code: int
    error: str | None = None
    files: tuple[LayerEntry, ...] = ()


@dataclass(frozen=True)
class _Job:
    """What every role of one run shares."""

    order: PluginOrder
    found: Plugin
    storage: ObjectStorage
    skill: tuple[str, str]
    work: Path
    launcher: Launcher


class PlacementRefused(ValueError):
    """A file `before` named could not be put in a role's HOME."""


def order_routes(order: PluginOrder, found: Plugin) -> tuple[RoleRoute, ...]:
    """Every role's route in the plugin's order; the first role's are the order's own
    fields, and the order's later roles must be the plugin's."""
    later = tuple(route.role for route in order.roles)
    if later != found.role_names[1:]:
        raise ValueError(
            f"the order's later roles {list(later)} are not the plugin's later roles"
            f" {list(found.role_names[1:])}"
        )
    first = RoleRoute(
        role=found.role_names[0],
        cli=order.cli,
        model=order.model,
        effort=order.effort,
        credential=order.credential,
        secret_version=order.secret_version,
        gateway_base_url=order.gateway_base_url,
    )
    return (first, *order.roles)


def _role_row(route: RoleRoute) -> PinnedCli:
    """The pinned row *route*'s CLI runs plugins with."""
    row = pinned_cli(route.cli)
    if row is None or row.run is None:
        raise ValueError(f"{route.cli} cannot run plugins")
    return row


def _no_token() -> str:
    """The token of a run handed no Google credentials."""
    raise RuntimeError("this run has no Google credentials for its step")


def _checked_files(returned: object, roles: Sequence[str]) -> RoleFiles:
    """What `before` returned, refused unless it maps the plugin's roles to paths that
    stay inside a HOME."""
    if not isinstance(returned, Mapping):
        raise ValueError("it must return a mapping of role to files")
    for role, files in returned.items():
        if role not in roles:
            raise ValueError(
                f"it names no role {role!r}; the plugin's are {list(roles)}"
            )
        for relative, source in files.items():
            if not is_normalized_relative(relative):
                raise ValueError(f"{relative!r} is not a path inside a HOME")
            if not (
                isinstance(source, str)
                or (isinstance(source, Path) and source.exists())
            ):
                raise ValueError(f"{relative!r} must be text or an existing local path")
    return cast(RoleFiles, returned)


def _place(home: Path, files: Mapping[str, Path | str]) -> None:
    """Put *files* in *home*: text written 0600, a local file or folder copied with its
    links left as links; nothing the platform already wrote is replaced."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for relative, source in files.items():
        target = home.joinpath(*PurePosixPath(relative).parts)
        if os.path.lexists(target):
            raise PlacementRefused(f"{relative!r} is already in the role's HOME")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if isinstance(source, str):
            with os.fdopen(os.open(target, flags, 0o600), "w", encoding="utf-8") as out:
                out.write(source)
        elif source.is_dir():
            shutil.copytree(source, target, symlinks=True)
        else:
            shutil.copy2(source, target, follow_symlinks=False)


def _prompt_text(out: Path, relative: str, material: Sequence[str]) -> str | None:
    """The text of the plain file *relative* in a report folder, None when absent; one
    past the report limit or holding a *material* value is refused."""
    path = out.joinpath(*PurePosixPath(relative).parts)
    stream = open_plain_file(out, path)
    if stream is None:
        return None
    limit = report_file_limit(relative)
    too_large = (
        f"a prompt file is past the {limit // (1024 * 1024)} MiB a reader can open"
    )
    with stream:
        if os.fstat(stream.fileno()).st_size > limit:
            raise ReportTooLarge(too_large)
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ReportTooLarge(too_large)
    if _holds_credential([data], material):
        raise ReportWithheld("a prompt file held the run's credential")
    return data.decode("utf-8", errors="replace")


#: Shown in place of a step's error that holds a credential shape anywhere.
_STEP_WITHHELD = "its error looked like it held a credential; it is not shown"


def _step_error(which: str, exc: BaseException, material: Sequence[str]) -> str:
    """Why the *which* step failed, as a result shows it: its error's tail, checked
    whole for a credential first."""
    said = f"{type(exc).__name__}: {exc}".encode()
    if _holds_credential([said], material):
        return f"the plugin's {which} step failed: {_STEP_WITHHELD}"
    shown = _cut(said[-ERROR_TAIL_BYTES:], whole=len(said) <= ERROR_TAIL_BYTES)
    return f"the plugin's {which} step failed: {shown}"


def _sum_usage(parts: Iterable[dict[str, int] | None]) -> dict[str, int] | None:
    """The roles' token counts summed; None when any is unknown or a total overflows."""
    totals: dict[str, int] = {}
    for part in parts:
        if part is None:
            return None
        for key, value in part.items():
            totals[key] = totals.get(key, 0) + value
    if any(total > MAX_TOKEN_COUNT for total in totals.values()):
        return None  # usage the columns cannot hold is lost, never the report
    return totals or None


def install_session_kit(
    found: Plugin, role: str, *, home: Path, skills: Path, base: Path | None = None
) -> None:
    """Give *role*'s session what its manifest row names: pinned plugins' skills beside
    the plugin's own, and its Claude Code settings as `~/.claude/settings.json`."""
    spec = next((r for r in found.manifest.roles if r.name == role), None)
    if spec is None:
        return
    if spec.claude_plugins:
        copy_skills(spec.claude_plugins, skills, base or CLAUDE_PLUGINS_DIR)
    if spec.claude_settings is not None:
        settings = home / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(found.folder / spec.claude_settings, settings)


async def _run_role(
    job: _Job,
    role: _Role,
    *,
    secret: str,
    binary: Path,
    staged: Path,
    move_inputs: bool,
    files: Mapping[str, Path | str],
    prompt: str | None,
    on_rotation: Callable[[str], Awaitable[None]] | None,
    served: Sequence[Served] = (),
    live: NamedObjectStore | None = None,
) -> _Exited:
    """Run one role's CLI once in a sandbox holding only its HOME (skill, inputs and the
    step's *files* installed), given *prompt* or the plugin's own instruction."""
    route, run, home, logs = role.route, role.row.run, role.home, role.logs
    assert run is not None
    found = job.found
    signin = secret if route.credential is CredentialKind.SIGNIN else None
    skills = home / run.skills_dir
    staged_input = _staged_input(job.skill, found)
    await job.storage.materialise_dir(
        job.skill[0], skills, select=lambda entry: not staged_input(entry)
    )
    install_session_kit(found, route.role, home=home, skills=skills)
    # Review (PR 1234), shown invalid: the agent works in HOME (`--workdir` in the
    # sandbox argv), so a skill's relative `inputs/...` paths, such as
    # skill-refinement's, resolve here; before, they named no existing folder.
    inputs = home / found.inputs.folder
    if staged.exists():
        if move_inputs:
            shutil.move(staged, inputs)
        else:
            shutil.copytree(staged, inputs, symlinks=True)
    out = home / found.report.folder
    out.mkdir()
    env = sandbox_env(role.row, home)
    env.update(
        routed_env(
            run,
            credential=route.credential,
            base_url=route.gateway_base_url,
            model=route.model,
        )
    )
    write_gateway_files(home, run, base_url=route.gateway_base_url, model=route.model)
    for one in served:
        env.update(subagent_env(one, home))
    # A runner row runs its image's interpreter over the include folder holding its
    # project, from a prompt file, and keeps results in the folder its globs name.
    project = graph_project(skills / job.skill[1], run) if run.command else None
    command = credential_command(
        [str(binary), *run.command[1:]],
        home=home,
        run=run,
        credential=route.credential,
        secret=secret,
    )
    _place(home, files)
    if prompt is None:
        prompt = found.instruction(
            job.order.target,
            list(job.order.target_ids),
            model=route.model,
            skill_dir=str(skills / job.skill[1]),
            out=str(out),
            inputs=str(inputs),
        )
    values: dict[str, str] = {}
    if project is not None:
        channel = gateway_channel(run)
        (home / RUN_DIR).mkdir()
        (home / PROMPT_FILE).write_text(prompt)
        values = {
            "project": str(project),
            "prompt_file": str(home / PROMPT_FILE),
            "run_dir": str(home / RUN_DIR),
            **({"provider": channel.harbor_provider} if channel else {}),
        }
    argv = run.argv_for(
        prompt=prompt, model=route.model, effort=route.effort, values=values
    )
    launch = sandboxed([*command, *argv], home=home, env=env, launcher=job.launcher)
    # The values a prompt-injected agent could print, before any sign-in refresh.
    pre_material = credential_material(secret, signin=signin is not None)
    for one in served:
        pre_material += credential_material(one.secret, signin=False)
    listing = listing_row(route.cli)

    signin_path = (
        home / listing.signin_file
        if signin is not None
        and listing is not None
        and listing.rotation_field
        and listing.signin_file is not None
        else None
    )
    cached_raw: bytes | None = None
    cached_material: tuple[str, ...] = pre_material

    def _current_material() -> tuple[str, ...]:
        """Pre-run credentials plus any sign-in rotated mid-run (content-cached)."""
        nonlocal cached_raw, cached_material
        if signin is None or listing is None or signin_path is None:
            return pre_material
        raw = read_plain_bytes(home, signin_path, max_bytes=MAX_SIGNIN_BYTES)
        if raw is None or raw == cached_raw:
            return cached_material
        cached_raw = raw
        current = rotation_of_bytes(listing, signin, raw)
        if current is not None:
            extra = tuple(
                token
                for token in credential_material(current, signin=True)
                if token not in cached_material
            )
            if extra:
                cached_material = cached_material + extra
        return cached_material

    def _live_scrub(text: str) -> str:
        """Mask live output with pre-run credentials and any sign-in rotated mid-run."""
        return native_trace.mask_text(text, _current_material())

    # The CLI's output stays outside the mounted HOME, out of the agent's reach.
    stdout_path, stderr_path = logs / "stdout.jsonl", logs / "stderr.txt"
    live_config = (
        RoleLiveConfig(
            store=live,
            work=job.work,
            analysis_id=job.order.analysis_id,
            role=route.role,
            agent=run.harbor_agent or route.cli,
            model=route.model,
            material=_current_material,
            scrub=_live_scrub,
            make_buffer=lambda: _StreamMaskBuffer(native_trace.mask_text),
        )
        if live is not None
        else None
    )
    exit_code, timed_out = await run_role_process(
        launch,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        timeout=found.manifest.agent_timeout_sec,
        stop=lambda process: _stop(process, launch),
        live=live_config,
    )
    rotated = (
        rotated_signin(listing, home, signin)
        if signin is not None and listing is not None
        else None
    )
    material = cached_material
    if rotated is not None:
        material += tuple(
            token
            for token in credential_material(rotated, signin=True)
            if token not in material
        )
    if rotated is not None and on_rotation is not None:
        # A refresh the CLI made, judged as model listing judges one, goes back.
        try:
            await on_rotation(rotated)
        except Exception as exc:
            # A lost refresh costs a re-login; a lost report costs the run.
            logger.warning("refreshed sign-in not handed back: %s", type(exc).__name__)
    # Every session is read by Harbor once, before the result: a subagent's spend is
    # only in its own file, and the result is written before any trace is uploaded.
    conversion = _conversion(
        run, route.model, logs.parent, events=stdout_path, project=project
    )
    if conversion is not None:
        convert_traces(home, logs, run.traces, conversion, role.conversions)
    lead = parse_usage(stdout_path)
    usage = session_usage(role.conversions) if role.conversions else lead
    if usage is not None and role.conversions and lead:
        # Sessions are files the agent can rewrite; the CLI's stdout, outside its
        # reach, is each count's floor.
        usage = {key: max(value, lead.get(key, 0)) for key, value in usage.items()}
    return _Exited(
        out=out,
        env=env,
        material=material,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        exit_code=exit_code,
        timed_out=timed_out,
        usage=usage,
        converted=conversion is not None,
    )


async def _finish_role(
    job: _Job, role: _Role, *, first: bool, input_digest: str | None
) -> _Finished:
    """A role's result once its CLI has exited, its report files uploaded. The first
    role's report must pass the plugin's own check and exist; a later role's only adds.
    """
    found, exited = job.found, role.exited
    assert exited is not None
    material = exited.material
    if exited.timed_out:
        timeout = found.manifest.agent_timeout_sec
        return _Finished(-1, f"the agent did not finish in {timeout}s")
    if exited.exit_code != 0:
        return _Finished(exited.exit_code, _tail(exited.stderr_path, material))
    check_home, check_out, check_env = role.home, exited.out, exited.env
    preparation_fields = None
    isolated = None
    try:
        if first and found.report.prepare_check:
            isolated = tempfile.TemporaryDirectory(
                prefix="ge-plugin-verified-", dir=job.work
            )
            role.checked = isolated  # later readers get what was checked and filed
            check_home = Path(isolated.name)
            check_out = check_home / found.report.folder
            copy_check_report(found, exited.out, check_out, material)
            # Review (#1320), shown invalid: the agent could edit its copy,
            # so the check needs a fresh one. The largest selection staged in
            # 136 s from a laptop, and the job holds an hour for staging.
            check_inputs = await stage_inputs(job.storage, job.skill, found, check_home)
            order_path = check_home / "order.json"
            order_path.write_text(
                json.dumps(
                    {
                        "target": job.order.target,
                        "target_ids": job.order.target_ids,
                    }
                )
            )
            preparation_fields = {
                "order": str(order_path),
                "inputs": str(check_inputs),
            }
            check_env = sandbox_env(role.row, check_home)
        if first:
            failed = await final_check(
                found,
                storage=job.storage,
                skill=job.skill,
                home=check_home,
                out=check_out,
                env=check_env,
                launcher=job.launcher,
                logs=role.logs,
                material=material,
                input_digest=input_digest,
                preparation_fields=preparation_fields,
            )
            if failed is not None:
                return _Finished(0, failed)
        try:
            files = await upload_report(found, check_out, job.storage, material)
        except (ReportTooLarge, ReportWithheld) as exc:
            return _Finished(0, str(exc))
        # An empty report uses the agent's last message as its reason.
        run = role.row.run
        assert run is not None
        error = (
            last_message(exited.stdout_path, material, harness=run.harbor_agent)
            if first and not files
            else None
        )
        return _Finished(0, error, tuple(files))
    except (ReportTooLarge, ReportWithheld) as exc:
        return _Finished(0, str(exc))


def _report_tree(found: Plugin, role: _Role) -> Path:
    """*role*'s report folder as checked: a prepare check's copy, if it made one."""
    if role.checked is not None:
        return Path(role.checked.name) / found.report.folder
    return cast(_Exited, role.exited).out


def _prompt_tree(found: Plugin, role: _Role, prompt_file: str) -> Path:
    """The folder holding *prompt_file*: a check's copy has recorded files only."""
    if found.records(prompt_file):
        return _report_tree(found, role)
    return cast(_Exited, role.exited).out


def _discard(role: _Role) -> None:
    """Remove a role's HOME, logs, checked report and the trajectories made of it."""
    if role.checked is not None:
        role.checked.cleanup()
    for converted in role.conversions.values():
        if converted.trajectory is not None:
            shutil.rmtree(converted.trajectory.parent, ignore_errors=True)
    shutil.rmtree(role.home, ignore_errors=True)
    shutil.rmtree(role.logs, ignore_errors=True)


async def run_plugin(
    order: PluginOrder,
    *,
    found: Plugin,
    storage: ObjectStorage,
    secret: str,
    work: Path,
    binary: Path,
    launcher: Launcher = SANDBOX,
    on_rotation: Callable[[str], Awaitable[None]] | None = None,
    on_result: Callable[[PluginResult], Awaitable[None]] | None = None,
    traces: TraceStore | None = None,
    role_binaries: Mapping[str, Path] | None = None,
    role_secret: Callable[[str], str] | None = None,
    token: Callable[[], str] | None = None,
) -> PluginResult:
    """Run the plugin's roles in order, each in a sandbox holding only its own HOME,
    between its `before` and `after` steps; file the result, then keep every trace."""
    routes = order_routes(order, found)
    rows = [_role_row(route) for route in routes]
    binaries = [binary]
    for route in routes[1:]:
        later_binary = (role_binaries or {}).get(route.role)
        if later_binary is None or role_secret is None:
            raise ValueError(f"this run has no binary or secret for role {route.role}")
        binaries.append(later_binary)
    skill = skill_reference_parts(order.skill)
    if skill is None:
        raise ValueError(f"not a skill reference: {order.skill!r}")
    before, after = load_step(found)
    many = len(routes) > 1
    specs = {role.name: role for role in found.manifest.roles}
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = _Job(order, found, storage, skill, work.resolve(), launcher)
    run_root = Path(tempfile.mkdtemp(prefix="ge-plugin-trusted-", dir=job.work))
    roles: list[_Role] = []
    try:
        # Staged once, in this trusted parent, outside every HOME: the step reads it and
        # each HOME gets a copy (the folder itself when nothing else reads it).
        staged = await stage_inputs(storage, skill, found, run_root)
        integrity = found.report.input_integrity
        input_digest = (
            staged_input_digest(staged / integrity.path, integrity.max_bytes)
            if integrity is not None and order.target == integrity.target
            else None
        )
        step_work = run_root / "work"
        step_work.mkdir()
        context = StepContext(
            plugin=found.name,
            analysis_id=order.analysis_id,
            target_ids=order.target_ids,
            project=order.secret_project or order.cas_project,
            token=token or _no_token,
            inputs=staged,
            work=step_work,
        )
        first_material = credential_material(
            secret, signin=order.credential is CredentialKind.SIGNIN
        )
        outcomes = {name: RoleOutcome(name) for name in found.role_names}
        merged: dict[str, LayerEntry] = {}
        failure: tuple[int, str | None] | None = None
        files: RoleFiles = {}
        if before is not None:
            try:
                files = _checked_files(
                    await asyncio.to_thread(before, context), found.role_names
                )
            except Exception as exc:
                failure = (1, _step_error("before", exc, first_material))
        attempting = routes[0].role
        try:
            for index, (route, row) in enumerate(zip(routes, rows, strict=True)):
                attempting = route.role
                if failure is not None:
                    break
                prompt: str | None = None
                role_secret_value = secret
                if index and specs[route.role].serves is not None:
                    continue  # it runs inside the role it serves, as a subagent
                if index:
                    spec = specs[route.role]
                    if spec.prompt_file is not None:
                        try:
                            prompt = _prompt_text(
                                _prompt_tree(found, roles[-1], spec.prompt_file),
                                spec.prompt_file,
                                cast(_Exited, roles[-1].exited).material,
                            )
                        except (ReportTooLarge, ReportWithheld) as exc:
                            # The prompt sits in the role's folder: withhold that too.
                            before_role = roles[-1].route.role
                            outcomes[before_role] = replace(
                                outcomes[before_role], report=None
                            )
                            message = f"{route.role}: {exc}" if many else str(exc)
                            outcomes[route.role] = RoleOutcome(
                                route.role, error=str(exc)
                            )
                            failure = (1, message)
                            break
                        if prompt is None:
                            break  # not asked for: it and every role after it stay out
                    assert role_secret is not None
                    role_secret_value = role_secret(route.secret_version)
                home = plugin_home(job.work, row, route.credential, role_secret_value)
                try:
                    logs = Path(
                        tempfile.mkdtemp(prefix="ge-plugin-logs-", dir=job.work)
                    )
                except BaseException:
                    shutil.rmtree(home, ignore_errors=True)
                    raise
                role = _Role(route, row, home, logs)
                roles.append(role)
                try:
                    role.exited = await _run_role(
                        job,
                        role,
                        secret=role_secret_value,
                        binary=binaries[index],
                        staged=staged,
                        move_inputs=not many and before is None and after is None,
                        files=files.get(route.role, {}),
                        prompt=prompt,
                        on_rotation=on_rotation if index == 0 else None,
                        served=_served(routes, rows, specs, route.role, role_secret),
                        live=traces if isinstance(traces, NamedObjectStore) else None,
                    )
                except PlacementRefused as exc:
                    text = f"the plugin's before step failed: {exc}"
                    outcomes[route.role] = RoleOutcome(route.role, error=text)
                    failure = (1, f"{route.role}: {text}" if many else text)
                    break
                finished = await _finish_role(
                    job, role, first=index == 0, input_digest=input_digest
                )
                ok = finished.exit_code == 0 and finished.error is None
                if index == 0 and not finished.files:
                    ok = False
                outcomes[route.role] = RoleOutcome(
                    route.role,
                    ran=True,
                    exit_code=finished.exit_code,
                    error=finished.error
                    or (None if ok else "the role wrote no report"),
                    # Only a report that passed its checks reaches the trusted step.
                    report=_report_tree(found, role) if ok else None,
                    scanned=frozenset(entry.path for entry in finished.files)
                    if ok
                    else frozenset(),
                )
                merged.update({entry.path: entry for entry in finished.files})
                if not ok:
                    named = finished.error
                    if named is not None and many:
                        named = f"{route.role}: {named}"
                    # A later refusal exits 0; earlier files would still file as ready.
                    failure = (finished.exit_code or (1 if index else 0), named)
                    break
        except Exception as exc:
            # A one-role plugin with no step fails as it always has.
            if not many and before is None and after is None:
                raise
            text = f"the plugin failed to run: {type(exc).__name__}"
            last = roles[-1] if roles and roles[-1].route.role == attempting else None
            exited_role = last.exited if last is not None else None
            outcomes[attempting] = RoleOutcome(
                attempting,
                ran=exited_role is not None,
                exit_code=exited_role.exit_code if exited_role is not None else None,
                error=text,
            )
            failure = (1, f"{attempting}: {text}" if many else text)
        usage = _sum_usage(role.exited.usage for role in roles if role.exited)
        stored: str | None = None
        try:
            stored = await store_manifest(list(merged.values()), storage)
        except ReportTooLarge as exc:
            failure = failure or (0, str(exc))
        except Exception as exc:
            if not many and before is None and after is None:
                raise
            failure = failure or (1, f"the report was not stored: {type(exc).__name__}")
        reported: Mapping[str, Any] | None = None
        if after is not None:
            outcome = StepOutcome(
                outcomes,
                None
                if failure is None
                else (failure[1] or "the first role wrote no report"),
            )
            try:
                reported = await asyncio.to_thread(after, context, outcome)
            except Exception as exc:
                message = _step_error("after", exc, first_material)
                failure = (
                    (failure[0] or 1, f"{failure[1]}; {message}")
                    if failure is not None and failure[1]
                    else (1, message)
                )
        if failure is not None:
            result = PluginResult(
                exit_code=failure[0],
                report=stored,
                usage=usage,
                error=failure[1],
                outcome=dict(reported) if reported else None,
            )
        else:
            result = PluginResult(
                exit_code=0,
                report=stored,
                usage=usage,
                outcome=dict(reported) if reported else None,
            )
        if on_result is not None:
            # Written before the traces: their upload is uncapped, and a container
            # killed during it must still leave the result the run is filed from.
            await on_result(result)
        return result
    finally:
        if traces is not None:
            for role in roles:
                if role.exited is None:
                    continue
                try:
                    role_spec = specs.get(role.route.role)
                    extra_traces = role_spec.traces if role_spec is not None else ()
                    await store_traces(
                        order.analysis_id,
                        home=role.home,
                        logs=role.logs,
                        globs=(*cast(PluginRun, role.row.run).traces, *extra_traces),
                        material=role.exited.material,
                        store=traces,
                        conversions=role.conversions if role.exited.converted else None,
                        prefix=f"roles/{role.route.role}/" if many else "",
                    )
                except Exception as exc:
                    # Lost traces cost the trace; never the run's result.
                    logger.warning("traces not kept: %s", type(exc).__name__)
        for role in roles:
            _discard(role)
        shutil.rmtree(run_root, ignore_errors=True)


def job_token() -> Callable[[], str]:
    """The job's own Google access token, from its application default credentials,
    which are not read until a step asks."""
    supply: Callable[[], str] | None = None

    def token() -> str:
        """A valid access token of the job's account."""
        nonlocal supply
        if supply is None:
            import google.auth

            from ge_core.gcp_batch.credentials import CLOUD_PLATFORM_SCOPE

            credentials, _ = google.auth.default(scopes=(CLOUD_PLATFORM_SCOPE,))
            supply = google_token(credentials)
        return supply()

    return token


def main(argv: list[str] | None = None) -> int:
    """`python -m ge_core.plugin_exec`: read the order, run it, write the result."""
    from ge_core.plugin_session import SESSION_ORDER_ENV
    from ge_core.plugin_session import main as session_main
    from ge_core.trace_convert import TRACE_CONVERT_ORDER_ENV
    from ge_core.trace_convert import main as trace_convert_main

    if SESSION_ORDER_ENV in os.environ:
        return session_main()
    if TRACE_CONVERT_ORDER_ENV in os.environ:
        return trace_convert_main(argv)
    parser = argparse.ArgumentParser(prog="ge-plugin-run")
    parser.add_argument("--work", type=Path, default=WORK_DIR)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    from ge_core.adapters.gcs_storage import GcsStorage
    from ge_core.gcp_batch.client import read_secret_version
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    order = PluginOrder.model_validate_json(os.environ.pop(ORDER_ENV))
    root = plugins_root()
    if root is None:
        raise SystemExit("this image carries no plugins")
    binary = plugin_binary(order.cli)
    if binary is None:
        raise SystemExit(f"this image carries no {order.cli}")
    role_binaries = {}
    for route in order.roles:
        later = plugin_binary(route.cli)
        if later is None:
            raise SystemExit(f"this image carries no {route.cli}")
        role_binaries[route.role] = Path(later)
    found = ordered_plugin(order, root)
    storage = GcsStorage(order.cas_bucket, project=order.cas_project)
    named = GcsNamedObjectStore(order.cas_bucket, project=order.cas_project)

    async def rotated(signin: str) -> None:
        """Add the CLI's refreshed sign-in as a new version of the run's secret."""
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        try:
            await asyncio.to_thread(
                client.add_secret_version,
                parent=order.secret_version.rsplit("/versions/", 1)[0],
                payload=secretmanager.SecretPayload(data=signin.encode()),
            )
        finally:
            client.transport.close()

    async def written(result: PluginResult) -> None:
        """Write the run's result document, which the worker files the run from."""
        await named.write(
            result_name(order.analysis_id),
            # An empty field stays out, so a worker older than this image can read it.
            result.model_dump_json(exclude_none=True).encode(),
        )

    async def _run() -> PluginResult:
        """Run the order and write its result, whatever the CLI did."""
        return await run_plugin(
            order,
            found=found,
            storage=storage,
            secret=read_secret_version(order.secret_version),
            work=args.work,
            binary=Path(binary),
            on_rotation=rotated,
            on_result=written,
            traces=named,
            role_binaries=role_binaries,
            role_secret=read_secret_version,
            token=job_token(),
            launcher=sandbox_launcher(),
        )

    result = asyncio.run(_run())
    logger.info("plugin run %s exited %s", order.analysis_id, result.exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
