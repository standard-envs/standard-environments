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
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import IO, Any, Protocol, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from ge_core.agy_usage import agy_counters, agy_usage
from ge_core.bundle import MAX_BUNDLE_ENTRIES, skill_reference_parts
from ge_core.claude_result import claude_result_text
from ge_core.claude_usage import claude_usage
from ge_core.cli_listing import listing_row, rotated_signin
from ge_core.file_scrub import READ_BYTES, scrubbed_run_file
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    LayerEntry,
    decode_layer_manifest,
    encode_layer_manifest,
)
from ge_core.native_projection_registry import incremental_projector_for
from ge_core.native_trace import event_lines
from ge_core.native_trace import mask_text as _masked
from ge_core.pinned_clis import (
    PinnedCli,
    PluginRun,
    child_env,
    make_home,
    pinned_cli,
    plain_file,
    plugin_binary,
)
from ge_core.plugin_atif import AtifLimitExceeded, atif_bytes
from ge_core.plugin_atif import mask_trajectory as mask_trajectory
from ge_core.ports.gateway_route import GATEWAY_PROTOCOL_DEFINITIONS, GatewayChannel
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    RUN_FILES_LIST,
    STAGE_CONCURRENCY,
    Plugin,
    copy_skill,
    file_entry,
    plugin,
    plugins_root,
)
from ge_core.secret_scan import DEFAULT_KEY_PREFIX, LeakScan, platform_key

logger = logging.getLogger(__name__)

#: The container's one input: a `PluginOrder` as JSON.
ORDER_ENV = "GE_PLUGIN_ORDER"
#: How much of the CLI's stderr a failed run keeps.
ERROR_TAIL_BYTES = 4096
#: Cloud Run's sandbox launcher (gen2, `--sandbox-launcher`); egress needs it as root.
SANDBOX = Path("/usr/local/gcp/bin/sandbox")
#: The sandbox inherits no environment, so the CLI's PATH is set explicitly.
SANDBOX_PATH = "/usr/local/bin:/usr/bin:/bin"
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
    """Sum terminal token counts, excluding streamed duplicates and cumulative repeats.
    Return None for absent usage or a total that overflows the column."""
    totals: dict[str, int] = {}
    cumulative: dict[str, int] = {}
    for line in event_lines(events, identity):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue  # banners and warnings are plain text
        if not isinstance(event, dict):
            continue
        if event.get("event") == "result":
            result = event.get("result")
            native = result.get("usage", {}) if isinstance(result, dict) else {}
            if isinstance(native, dict):
                cumulative.update(agy_counters(native))
            continue
        usage = event.get("usage")
        if event.get("type") not in ("turn.completed", "result") or not isinstance(
            usage, dict
        ):
            continue
        if event.get("type") == "result":
            usage = claude_usage(usage)
        for key, value in usage.items():
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                totals[key] = totals.get(key, 0) + value
    for key, value in agy_usage(cumulative).items():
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


def _holds_material(path: Path, material: Sequence[str]) -> bool:
    """Whether the file at *path* holds any *material* value, read 1 MiB at a time with
    an overlap as long as the longest value."""
    pattern = re.compile(b"|".join(re.escape(value.encode()) for value in material))
    overlap = max(len(value.encode()) for value in material)
    tail = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            window = tail + chunk
            if pattern.search(window):
                return True
            tail = window[-overlap:]
    return False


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
        if not (found.records(relative) and plain_file(out, path)):
            continue
        size = path.stat().st_size
        if size > report_file_limit(relative):
            # No path in the message: an agent-chosen name can be key-shaped.
            raise ReportTooLarge(
                "a report file is past the "
                f"{report_file_limit(relative) // (1024 * 1024)} MiB "
                "a reader can open"
            )
        # No report-specific count: every bundle's entry limit, folders included.
        folders |= report_folders([relative])
        if len(files) + 1 + len(folders) > MAX_BUNDLE_ENTRIES:
            raise ReportTooLarge(
                f"the report holds more than {MAX_BUNDLE_ENTRIES} entries"
            )
        # A file's name is shown to readers as well as its bytes.
        held = any(value in relative for value in material)
        if material and (held or _holds_material(path, material)):
            raise ReportWithheld(
                "a report file held the run's credential; none was filed"
            )
        files.append(file_entry(relative, path))
    return files


async def store_report(
    found: Plugin,
    out: Path,
    storage: ObjectStorage,
    material: Sequence[str] = (),
) -> str | None:
    """The files *found* records from *out*, stored as one layer; None when none or when
    one holds a *material* value (`ReportWithheld`)."""
    # Review note: no race here. `sandbox do` deletes the sandbox when its command
    # exits, so nothing the agent ran still writes this tree; `put_file` checks digests.
    files = _report_files(found, out, material)
    if not files:
        return None
    folders = report_folders(entry.path for entry in files)
    entries = [*files, *(LayerEntry(folder, directory=True) for folder in folders)]
    body = encode_layer_manifest(sorted(entries, key=lambda entry: entry.path))
    # Filing refuses the same manifest, so nothing is uploaded for one it would.
    if len(body) > MAX_REPORT_MANIFEST_BYTES:
        raise ReportTooLarge("the report's manifest is past the 16 MiB a reader opens")
    for entry in files:
        assert entry.digest is not None
        await storage.put_file(out / entry.path, expected_digest=entry.digest)
    manifest = await storage.put_bytes(body, content_type=CONTENT_TYPE)
    return manifest.digest


def _trace_files(
    home: Path, logs: Path, globs: Sequence[str]
) -> list[tuple[str, Path, tuple[int, int]]]:
    """Each trace file, the name it is kept under and its identity (device, inode):
    the CLI's own output from *logs*, then each link-free file a row's glob names."""
    found = [
        (f"cli/{path.name}", path)
        for path in sorted(logs.iterdir())
        if path.is_file() and plain_file(logs, path)
    ]
    for pattern in globs:
        found += [
            (f"home/{path.relative_to(home).as_posix()}", path)
            for path in sorted(home.glob(pattern))
            if plain_file(home, path)
        ]
    files = []
    for name, path in found:
        try:
            info = path.lstat()
        except OSError:
            continue  # gone since the check: nothing to keep
        files.append((name, path, (info.st_dev, info.st_ino)))
    return files


def mask_native(
    source: Path,
    target: IO[str],
    material: Sequence[str],
    *,
    identity: tuple[int, int] | None = None,
    directory: Path | None = None,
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
    else:
        with source.open(encoding="utf-8", errors="replace") as stream:
            _mask_stream(stream, target, material)


#: How much of a trace is read at a time, and the longest line masked whole.
TRACE_CHUNK = 1024 * 1024
TRACE_HOLD = 16 * 1024 * 1024
#: Where a line past the hold is cut: characters no credential value holds.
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


def _mask_stream(source: IO[str], target: IO[str], material: Sequence[str]) -> None:
    """Copy *source* to *target* masked a line at a time, holding at most `TRACE_HOLD`:
    only a longer line is cut, where no credential value has a character."""
    carry = ""
    for piece in iter(lambda: source.read(TRACE_CHUNK), ""):
        text = carry + piece
        cut = text.rfind("\n")
        begin = text.rfind(_KEY_BEGIN)
        end = text.find(_KEY_END, begin) if begin >= 0 else -1
        if begin >= 0 and (end < 0 or text.find("\n", end) < 0):
            cut = min(cut, text.rfind("\n", 0, begin))  # a key block is masked whole
        # Every read without a newline checks the hold below, so a line that ends in one
        # was already cut within it (Codex, PR 883, shown invalid): no carry passes
        # TRACE_HOLD + TRACE_CHUNK.
        if cut < 0:
            if len(text) < TRACE_HOLD:
                carry = text  # a shape can span spaces and quotes: mask the line whole
                continue
            # A key block still open at the hold is cut too (Codex, PR 883, edge case):
            # a real PEM key is a few KiB, so 16 MiB without its END line is no key.
            # Hold back a value's length, so one running into the next read stays.
            longest = max((len(value) for value in material), default=1)
            cut = max(text.rfind(mark, 0, len(text) - longest + 1) for mark in _CUTS)
            if cut < 0:
                cut = len(text) - longest
            cut = _clear_cut(text, cut, material)
        target.write(_masked(text[: cut + 1], material))
        carry = text[cut + 1 :]
    if carry:
        target.write(_masked(carry, material))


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
        if not plain_file(trace.parent, sibling):
            continue
        info = sibling.lstat()
        try:
            data = atif_bytes(sibling, (info.st_dev, info.st_ino))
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
        if (
            events is not None
            and run.harbor_stream
            and plain_file(events.parent, events)
        ):
            stream_info = events.stat()
            usage_source = (stream_info.st_dev, stream_info.st_ino)
            try:
                stream = atif_bytes(events, usage_source)
            except AtifLimitExceeded:
                limited_events = events
            else:
                (logs / run.harbor_stream).write_bytes(stream)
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
    for name, path, identity in files:
        if not name.startswith("home/") or identity in conversions:
            continue  # the CLI's own output, or a hard link to a converted file
        try:
            converted = convert(path, identity)
            if converted is not None:
                conversions[identity] = converted
        except Exception as exc:
            logger.warning("session %s not converted: %s", name, type(exc).__name__)
            conversions[identity] = Converted(None, error=type(exc).__name__)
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
) -> int:
    """Keep every trace file of a run, masked in bounded pieces, whole and uncapped, and
    beside each HOME trace its trajectory from *conversions*; how many were kept."""
    kept = 0
    used: set[str] = set()
    seen: set[tuple[int, int]] = set()
    for index, (name, path, identity) in enumerate(_trace_files(home, logs, globs)):
        if identity in seen:
            continue  # a hard link to a file already kept
        seen.add(identity)
        safe = _masked(name, material)  # the agent names the files it writes
        # A masked name, or one already taken, gets the file's index until it is unique.
        name = safe if safe == name else f"{safe}.{index}"
        while name in used:
            name = f"{name}.{index}"
        used.add(name)
        try:
            # Review (2026-10-12), shown invalid: the file opened must be the inode
            # checked under HOME, and the sandbox sees only HOME, so no outside file
            # can be linked in. A trace the agent spoils is skipped, never the run's
            # failure: the principal's rule that traces never fail a run.
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            with open(
                os.open(path, flags), encoding="utf-8", errors="replace"
            ) as source:
                opened = os.fstat(source.fileno())
                if not stat.S_ISREG(opened.st_mode) or (
                    (opened.st_dev, opened.st_ino) != identity
                ):
                    raise ValueError("not the file that was checked")
                # Masked straight into the upload: no second copy in the job's memory.
                # Review (PR 883), edge case: a stream failing midway leaves its masked
                # object cut short (logged below); the job's account may only create,
                # by the principal's choice, so it cannot delete it.
                with store.open_write(trace_name(analysis_id, name)) as target:
                    if path.suffix == ".db":
                        mask_native(
                            path,
                            target,
                            material,
                            identity=identity,
                            directory=logs.parent,
                        )
                    else:
                        _mask_stream(source, target, material)
            kept += 1
        except Exception as exc:
            logger.warning("trace %s not kept: %s", name, type(exc).__name__)
            continue
        if (
            conversions is not None
            and identity in conversions
            and name.startswith("home/")
        ):
            kept += _keep_trajectory(
                analysis_id, name, conversions.get(identity), material, store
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
    """The Cloud Run execution's timeout: the agent's, plus staging and finishing."""
    return found.manifest.agent_timeout_sec + STAGE_RESERVE_SEC + FINISH_RESERVE_SEC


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


async def final_check(
    found: Plugin,
    *,
    skill: tuple[str, str],
    home: Path,
    out: Path,
    env: dict[str, str],
    launcher: Path,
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
    # of the skill, without the staged inputs, which may be gigabytes.
    deadline = asyncio.get_running_loop().time() + CHECK_TIMEOUT_SEC
    fresh = Path(tempfile.mkdtemp(prefix="ge-plugin-check-", dir=home)) / skill[1]
    copy_skill(found, fresh)
    fields = {"skill_dir": str(fresh), "out": str(out), **(preparation_fields or {})}
    if found.report.prepare_check:
        preparation = [part.format(**fields) for part in found.report.prepare_check]
        with (logs / "prepare.txt").open("wb") as output:
            process = await asyncio.create_subprocess_exec(
                *sandboxed(
                    preparation, home=home, env=env, launcher=launcher, egress=False
                ),
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                code = await asyncio.wait_for(
                    process.wait(), max(0, deadline - asyncio.get_running_loop().time())
                )
            except asyncio.CancelledError:
                process.kill()
                await process.wait()
                raise
            except TimeoutError:
                process.kill()
                await process.wait()
                return "the plugin's trusted preparation did not finish"
        if code != 0:
            return "the plugin's trusted preparation refused the report"

    argv = [part.format(**fields) for part in found.report.check]
    if input_digest is not None and found.report.input_integrity is not None:
        env = {**env, found.report.input_integrity.environment_variable: input_digest}
    said = logs / "check.txt"
    with said.open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            *sandboxed(argv, home=home, env=env, launcher=launcher, egress=False),
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            code = await asyncio.wait_for(
                process.wait(), max(0, deadline - asyncio.get_running_loop().time())
            )
        except asyncio.CancelledError:
            process.kill()
            await process.wait()
            raise
        except TimeoutError:
            process.kill()
            await process.wait()
            return "the plugin's final check did not finish"
    if code == 0:
        return None
    return f"the plugin's final check refused the report: {_tail(said, material)}"


def sandboxed(
    argv: list[str],
    *,
    home: Path,
    env: dict[str, str],
    launcher: Path,
    egress: bool = True,
) -> list[str]:
    """*argv* as `sandbox do` runs it: egress on unless *egress* is False, HOME mounted
    at the same path, and only *env* set (no metadata server or container env)."""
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


def graph_project(skill_dir: Path, run: PluginRun) -> Path:
    """The folder a runner row runs: the published include holding the row's project
    file (`skill_layout` nests an include under its name), else the skill folder."""
    held = sorted(skill_dir.glob(f"*/{run.project_file}")) if run.project_file else []
    return held[0].parent if held else skill_dir


def write_gateway_files(home: Path, run: PluginRun, *, base_url: str | None) -> None:
    """Write the files a gateway-routed run's CLI reads beside its env, into its HOME;
    none for a run with no gateway address. They hold the address, never a key."""
    channel = gateway_channel(run)
    if base_url is None or channel is None:
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for relative, text in run.gateway_files.items():
        path = home / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as output:
            output.write(text.replace("{base_url}", channel.endpoint(base_url)))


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


async def run_plugin(
    order: PluginOrder,
    *,
    found: Plugin,
    storage: ObjectStorage,
    secret: str,
    work: Path,
    binary: Path,
    launcher: Path = SANDBOX,
    on_rotation: Callable[[str], Awaitable[None]] | None = None,
    on_result: Callable[[PluginResult], Awaitable[None]] | None = None,
    traces: TraceStore | None = None,
) -> PluginResult:
    """Install the skill in a fresh HOME, run the CLI once in a sandbox holding only
    that HOME, store its report, hand the result to *on_result*, then keep traces."""
    row = pinned_cli(order.cli)
    if row is None or row.run is None:
        raise ValueError(f"{order.cli} cannot run plugins")
    harness = row.run.harbor_agent
    skill = skill_reference_parts(order.skill)
    if skill is None:
        raise ValueError(f"not a skill reference: {order.skill!r}")
    signin = secret if order.credential is CredentialKind.SIGNIN else None
    home = plugin_home(work, row, order.credential, secret)
    logs = Path(tempfile.mkdtemp(prefix="ge-plugin-logs-", dir=work.resolve()))
    conversions: dict[tuple[int, int], Converted] = {}
    try:
        skills = home / row.run.skills_dir
        staged_input = _staged_input(skill, found)
        await storage.materialise_dir(
            skill[0], skills, select=lambda entry: not staged_input(entry)
        )
        # Review (PR 1234), shown invalid: the agent works in HOME (`--workdir` in the
        # sandbox argv), so a skill's relative `inputs/...` paths, such as
        # trace-to-skill's, resolve here; before, they named no existing folder.
        inputs = await stage_inputs(storage, skill, found, home)
        integrity = found.report.input_integrity
        input_digest = (
            staged_input_digest(inputs / integrity.path, integrity.max_bytes)
            if integrity is not None and order.target == integrity.target
            else None
        )
        out = home / found.report.folder
        out.mkdir()
        env = {**child_env(row, home), "PATH": SANDBOX_PATH}
        env.update(
            routed_env(
                row.run,
                credential=order.credential,
                base_url=order.gateway_base_url,
                model=order.model,
            )
        )
        write_gateway_files(home, row.run, base_url=order.gateway_base_url)
        # A runner row runs its image's interpreter over the include folder holding its
        # project, from a prompt file, and keeps results in the folder its globs name.
        project = graph_project(skills / skill[1], row.run) if row.run.command else None
        command = credential_command(
            [str(binary), *row.run.command[1:]],
            home=home,
            run=row.run,
            credential=order.credential,
            secret=secret,
        )
        prompt = found.instruction(
            order.target,
            list(order.target_ids),
            model=order.model,
            skill_dir=str(skills / skill[1]),
            out=str(out),
            inputs=str(inputs),
        )
        values: dict[str, str] = {}
        if project is not None:
            channel = gateway_channel(row.run)
            (home / RUN_DIR).mkdir()
            (home / PROMPT_FILE).write_text(prompt)
            values = {
                "project": str(project),
                "prompt_file": str(home / PROMPT_FILE),
                "run_dir": str(home / RUN_DIR),
                **({"provider": channel.harbor_provider} if channel else {}),
            }
        argv = row.run.argv_for(
            prompt=prompt, model=order.model, effort=order.effort, values=values
        )
        launch = sandboxed([*command, *argv], home=home, env=env, launcher=launcher)
        # The CLI's output stays outside the mounted HOME, out of the agent's reach.
        stdout_path, stderr_path = logs / "stdout.jsonl", logs / "stderr.txt"
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *launch, stdout=stdout, stderr=stderr
            )
            timeout = found.manifest.agent_timeout_sec
            timed_out = False
            try:
                exit_code = await asyncio.wait_for(process.wait(), timeout)
            except TimeoutError:
                # Stopped, not returned: a refresh it made still goes back below.
                # Review (PR 827), edge case: an agent outliving this kill writes only
                # what it could before; rotated_signin judges the file, no report is
                # read on this path, and the container exits once the result is out.
                process.kill()
                await process.wait()
                exit_code, timed_out = -1, True
        listing = listing_row(order.cli)
        rotated = (
            rotated_signin(listing, home, signin)
            if signin is not None and listing is not None
            else None
        )
        # The values a prompt-injected agent could print, before and after a refresh.
        material = credential_material(secret, signin=signin is not None)
        if rotated is not None:
            material += credential_material(rotated, signin=True)
        if rotated is not None and on_rotation is not None:
            # A refresh the CLI made, judged as model listing judges one, goes back.
            try:
                await on_rotation(rotated)
            except Exception as exc:
                # A lost refresh costs a re-login; a lost report costs the run.
                logger.warning(
                    "refreshed sign-in not handed back: %s", type(exc).__name__
                )
        # Every session is read by Harbor once, before the result: a subagent's spend is
        # only in its own file, and the result is written before any trace is uploaded.
        conversion = _conversion(
            row.run, order.model, logs.parent, events=stdout_path, project=project
        )
        if conversion is not None:
            convert_traces(home, logs, row.run.traces, conversion, conversions)
        lead = parse_usage(stdout_path)
        usage = session_usage(conversions) if conversions else lead
        if usage is not None and conversions and lead:
            # Sessions are files the agent can rewrite; the CLI's stdout, outside its
            # reach, is each count's floor.
            usage = {key: max(value, lead.get(key, 0)) for key, value in usage.items()}

        async def ended() -> PluginResult:
            """The run's result once the CLI has exited, its report stored."""
            if timed_out:
                return PluginResult(
                    exit_code=-1,
                    usage=usage,
                    error=f"the agent did not finish in {timeout}s",
                )
            if exit_code != 0:
                return PluginResult(
                    exit_code=exit_code, usage=usage, error=_tail(stderr_path, material)
                )
            check_home, check_out, check_env = home, out, env
            preparation_fields = None
            isolated = None
            try:
                if found.report.prepare_check:
                    isolated = tempfile.TemporaryDirectory(
                        prefix="ge-plugin-verified-", dir=work.resolve()
                    )
                    check_home = Path(isolated.name)
                    check_out = check_home / found.report.folder
                    copy_check_report(found, out, check_out, material)
                    # Review (#1320), shown invalid: the agent could edit its copy,
                    # so the check needs a fresh one. The largest selection staged in
                    # 136 s from a laptop, and the job holds an hour for staging.
                    check_inputs = await stage_inputs(storage, skill, found, check_home)
                    order_path = check_home / "order.json"
                    order_path.write_text(
                        json.dumps(
                            {"target": order.target, "target_ids": order.target_ids}
                        )
                    )
                    preparation_fields = {
                        "order": str(order_path),
                        "inputs": str(check_inputs),
                    }
                    check_env = {**child_env(row, check_home), "PATH": SANDBOX_PATH}
                failed = await final_check(
                    found,
                    skill=skill,
                    home=check_home,
                    out=check_out,
                    env=check_env,
                    launcher=launcher,
                    logs=logs,
                    material=material,
                    input_digest=input_digest,
                    preparation_fields=preparation_fields,
                )
                if failed is not None:
                    return PluginResult(exit_code=0, usage=usage, error=failed)
                try:
                    report = await store_report(found, check_out, storage, material)
                except (ReportTooLarge, ReportWithheld) as exc:
                    return PluginResult(exit_code=0, usage=usage, error=str(exc))
                # An empty report uses the agent’s last message as its reason.
                error = (
                    last_message(stdout_path, material, harness=harness)
                    if report is None
                    else None
                )
                return PluginResult(
                    exit_code=0, report=report, usage=usage, error=error
                )
            except (ReportTooLarge, ReportWithheld) as exc:
                return PluginResult(exit_code=0, usage=usage, error=str(exc))
            finally:
                if isolated is not None:
                    isolated.cleanup()

        try:
            result = await ended()
            if on_result is not None:
                # Written before the traces: their upload is uncapped, and a container
                # killed during it must still leave the result the run is filed from.
                await on_result(result)
            return result
        finally:
            if traces is not None:
                try:
                    await store_traces(
                        order.analysis_id,
                        home=home,
                        logs=logs,
                        globs=row.run.traces,
                        material=material,
                        store=traces,
                        conversions=conversions if conversion is not None else None,
                    )
                except Exception as exc:
                    # Lost traces cost the trace; never the run's result.
                    logger.warning("traces not kept: %s", type(exc).__name__)
    finally:
        for converted in conversions.values():
            if converted.trajectory is not None:
                shutil.rmtree(converted.trajectory.parent, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    """`python -m ge_core.plugin_exec`: read the order, run it, write the result."""
    from ge_core.plugin_session import SESSION_ORDER_ENV
    from ge_core.plugin_session import main as session_main

    if SESSION_ORDER_ENV in os.environ:
        return session_main()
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
            result_name(order.analysis_id), result.model_dump_json().encode()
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
        )

    result = asyncio.run(_run())
    logger.info("plugin run %s exited %s", order.analysis_id, result.exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
