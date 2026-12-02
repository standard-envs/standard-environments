"""Trusted conversation lifecycle shared by isolated native CLI adapters."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ge_core.cli_listing import listing_row, rotated_signin
from ge_core.conversation import CONVERSATION_HARNESSES
from ge_core.conversation_harness import ConversationHarness
from ge_core.conversation_tools import DEFAULT_PLUGIN, tool_spec
from ge_core.native_trace import mask_text as _masked
from ge_core.pinned_clis import (
    PinnedCli,
    child_env,
    open_plain_file,
    pinned_cli,
    plugin_binary,
)
from ge_core.plugin_atif import mask_trajectory
from ge_core.plugin_exec import (
    SANDBOX,
    SANDBOX_PATH,
    WORK_DIR,
    CredentialKind,
    _converter,
    _unsplit_cut,
    credential_command,
    credential_material,
    mask_native,
    plugin_home,
    routed_env,
    sandboxed,
    write_gateway_files,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import plugin, plugins_root
from ge_core.thread_work import shielded_thread

SESSION_ORDER_ENV = "GE_PLUGIN_SESSION_ORDER"
SESSION_LIFETIME_SECONDS = 6600


class SessionOrder(BaseModel):
    """A worker-issued generation order; secrets travel only through Secret Manager."""

    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    generation: int = Field(ge=1)
    api_url: str
    plugin: str = DEFAULT_PLUGIN
    cli: str = "codex"
    model: str
    effort: str | None = None
    skill_text: str = ""
    plugin_version: str
    credential: CredentialKind
    secret_version: str
    cas_bucket: str
    cas_project: str
    checkpoint_digest: str | None = None
    thread_id: str | None = None
    token_totals: dict[str, int] = Field(default_factory=dict)
    idle_seconds: int = Field(default=600, ge=1, le=1800)
    #: The gateway's runtime address when the API key is the generation's gateway key.
    gateway_base_url: str | None = None


#: A gateway's answers for an API that is away: a deploy measured 49 seconds of them.
AWAY_STATUSES = frozenset({502, 503, 504})


#: The API took the request and did not answer in time; it is slow, not away.
_ANSWER_TIMEOUTS = (httpx.ReadTimeout, httpx.WriteTimeout)


def _api_is_away(exc: httpx.TransportError | httpx.HTTPStatusError) -> bool:
    """Treat transport and non-JSON gateway/listener errors as temporary outages.
    JSON application errors retain their short retry budget."""
    if isinstance(exc, httpx.TransportError):
        return True
    media_type = exc.response.headers.get("content-type", "")
    return exc.response.status_code in AWAY_STATUSES and "json" not in media_type


class Broker:
    """Retry transport failures with stable event IDs and bounded request timeouts."""

    def __init__(self, order: SessionOrder, token: str) -> None:
        """Keep the capability solely in the trusted parent process."""
        self.away_seconds = order.idle_seconds
        self.client = httpx.AsyncClient(
            base_url=f"{order.api_url.rstrip('/')}/task-qa/runtime/{order.session_id}/{order.generation}/",
            headers={"X-QA-Capability": token},
            timeout=120,
        )

    async def post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        retry_timeouts: bool = True,
    ) -> Any:
        """Retry a server error four times, and an API that is away for as long as this
        runtime would sit idle, so a deploy does not end a live conversation."""
        started, attempt, server_errors = time.monotonic(), 0, 0
        while True:
            try:
                response = await self.client.post(path, json=body or {})
                if response.status_code < 500:
                    response.raise_for_status()
                    return response.json()
                response.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code < 500
                ):
                    raise
                if not retry_timeouts and isinstance(exc, _ANSWER_TIMEOUTS):
                    raise
                if _api_is_away(exc):
                    # Review (PR 1321), edge case: this outlasts the 6600-second loop
                    # only for a ten-minute outage in its last seconds; no cleanup
                    # reaches an absent API, and the next message restarts the session.
                    if time.monotonic() - started >= self.away_seconds:
                        raise
                else:
                    server_errors += 1
                    if server_errors == 4:
                        raise
                await asyncio.sleep(2 ** min(attempt, 3))
                attempt += 1

    async def wait_command(
        self, deadline: float, *, turn_id: str | None = None
    ) -> dict[str, Any] | None:
        """Wait through reconnects without extending the caller's absolute deadline."""
        attempt = server_errors = 0
        away_since: float | None = None
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    try:
                        async with self.client.stream(
                            "GET", "events", timeout=httpx.Timeout(120, read=None)
                        ) as response:
                            response.raise_for_status()
                            async for line in response.aiter_lines():
                                if line == "event: reconnect":
                                    raise httpx.ReadError(
                                        "Command listener disconnected"
                                    )
                                if line == "event: unavailable":
                                    raise RuntimeError(
                                        "Conversation runtime access expired"
                                    )
                                if not line.startswith("data: "):
                                    continue
                                state = json.loads(line[6:])
                                away_since = None
                                server_errors = 0
                                if state["command"] == "idle":
                                    continue
                                if turn_id is None or (
                                    state["command"] == "interrupt"
                                    and state.get("turn_id") == turn_id
                                ):
                                    return state
                            raise httpx.ReadError("Command stream disconnected")
                    except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                        if (
                            isinstance(exc, httpx.HTTPStatusError)
                            and exc.response.status_code < 500
                        ):
                            raise
                        if _api_is_away(exc):
                            away_since = (
                                away_since
                                if away_since is not None
                                else time.monotonic()
                            )
                            if time.monotonic() - away_since >= self.away_seconds:
                                raise
                        else:
                            server_errors += 1
                            if server_errors == 4:
                                raise
                    await asyncio.sleep(2 ** min(attempt, 3))
                    attempt += 1
        except TimeoutError:
            return None

    async def tool(self, body: dict[str, Any]) -> Any:
        """Return actionable tool refusals without retrying invalid model arguments; a
        call the API took too long to answer is reported once, and never sent again."""
        try:
            return await self.post("tools", body, retry_timeouts=False)
        except _ANSWER_TIMEOUTS:
            return {
                "error": "The tool call timed out and was not retried.",
                "status": 504,
            }
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                raise
            try:
                detail = exc.response.json().get("detail", "Evidence request refused")
            except (ValueError, AttributeError):
                detail = "Evidence request refused"
            return {"error": detail, "status": exc.response.status_code}

    async def event(
        self, kind: str, payload: dict[str, Any], turn_id: str | None = None
    ) -> None:
        """An event's identity survives response loss and retry."""
        await self.post(
            "events",
            {
                "event_id": str(uuid4()),
                "turn_id": turn_id,
                "kind": kind,
                "payload": payload,
            },
        )


def file_digest(path: Path) -> str:
    """Hash an artifact without loading the whole trace into memory."""
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _native_digests(home: Path, cli: str, material: tuple[str, ...]) -> set[str]:
    """Fingerprint declared resume state, falling back to native transcript contents."""
    row = pinned_cli(cli)
    assert row is not None and row.run is not None
    digests = set()
    for pattern in row.run.checkpoint_traces or row.run.traces:
        for source in home.glob(pattern):
            stream = open_plain_file(home, source)
            if stream is None:
                continue
            with (
                stream,
                tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=home) as masked,
            ):
                info = os.fstat(stream.fileno())
                mask_native(
                    source,
                    masked,
                    material,
                    identity=(info.st_dev, info.st_ino),
                    directory=home.parent,
                    stream=stream,
                )
                masked.flush()
                masked.seek(0)
                digest = hashlib.sha256()
                while chunk := masked.read(65536):
                    digest.update(chunk.encode("utf-8"))
                digests.add("sha256:" + digest.hexdigest())
    return digests


async def _read_native_digests(
    home: Path, cli: str, material: tuple[str, ...]
) -> set[str]:
    """Drain fingerprint work on cancellation before the session removes HOME."""
    return await shielded_thread(_native_digests, home, cli, material)


async def _wait_native_change(
    home: Path, cli: str, material: tuple[str, ...], previous: set[str]
) -> None:
    """Allow two seconds for native persistence without repeating conversion/upload."""
    deadline = time.monotonic() + 2
    while not (await _read_native_digests(home, cli, material)) - previous:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                "Acknowledged turn has no fresh native transcript checkpoint"
            )
        await asyncio.sleep(min(0.1, remaining))


def _stage_checkpoint(
    kept: Path,
    home: Path,
    scratch: Path,
    cli: str,
    model: str,
    material: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Mask, convert and hash retained files entirely on the filesystem worker."""
    row = pinned_cli(cli)
    assert row is not None and row.run is not None
    kept.mkdir(mode=0o700)
    artifacts: list[dict[str, Any]] = []
    convert = (
        _converter(row.run, model, scratch, home=home)
        if row.run.event_trace
        else _converter(row.run, model, scratch)
    )
    for pattern in (*row.run.traces, *row.run.checkpoint_traces):
        for source in home.glob(pattern):
            stream = open_plain_file(home, source)
            if stream is None:
                continue
            relative = source.relative_to(home)
            target = kept / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with stream, target.open("w") as target_file:
                info = os.fstat(stream.fileno())
                mask_native(
                    source,
                    target_file,
                    material,
                    identity=(info.st_dev, info.st_ino),
                    directory=scratch,
                    stream=stream,
                )
            artifacts.append(
                {
                    "path": str(relative),
                    "digest": file_digest(target),
                    "format": "native",
                    "atif_status": "failed" if convert else "unavailable",
                    "size_bytes": target.stat().st_size,
                }
            )
            native = artifacts[-1]
            eligible = (
                row.run.harbor_source is None or source.name == row.run.harbor_source
            )
            if pattern in row.run.checkpoint_traces:
                native["encoding"] = "agy-sqlite-v1"
                native["atif_status"] = "unavailable"
            elif convert and eligible:
                info = target.stat()
                try:
                    atif = convert(target, (info.st_dev, info.st_ino))
                except Exception:
                    logging.getLogger(__name__).warning(
                        "ATIF conversion failed; retaining native checkpoint"
                    )
                    atif = None
                if atif:
                    try:
                        retained_atif = kept / (str(relative) + ".atif.json")
                        with retained_atif.open("w") as target_file:
                            mask_trajectory(atif, target_file, material)
                        native["atif_status"] = "converted"
                        artifacts.append(
                            {
                                "path": str(relative) + ".atif.json",
                                "digest": file_digest(retained_atif),
                                "format": "atif",
                                "size_bytes": retained_atif.stat().st_size,
                            }
                        )
                    except ValueError:
                        retained_atif.unlink(missing_ok=True)
                        logging.getLogger(__name__).warning(
                            "Invalid ATIF conversion; retaining native checkpoint"
                        )
                    finally:
                        shutil.rmtree(atif.parent)
            else:
                native["atif_status"] = "unavailable"
    return artifacts


async def checkpoint(
    storage: ObjectStorage,
    home: Path,
    scratch: Path,
    cli: str,
    model: str,
    material: tuple[str, ...],
) -> tuple[str, list[dict[str, Any]]]:
    """Retain masked rollouts without blocking interrupt or lease callbacks."""
    kept = scratch / f"checkpoint-{uuid4()}"
    try:
        artifacts = await shielded_thread(
            _stage_checkpoint, kept, home, scratch, cli, model, material
        )
        for artifact in artifacts:
            stored = await storage.put_file(
                kept / artifact["path"], expected_digest=artifact["digest"]
            )
            artifact["digest"] = stored.digest
        saved = await storage.put_dir_layered(kept)
        return saved.digest, artifacts
    finally:
        await asyncio.to_thread(shutil.rmtree, kept)


def _window(material: tuple[str, ...]) -> int:
    """The trailing text a stream keeps back: a token's size, or the longest value."""
    return max(1024, max(map(len, material), default=0))


def masked_prefix(buffer: str, material: tuple[str, ...]) -> tuple[str, str]:
    """Keep a trailing token-sized window and never split a known secret value, shape
    match or keyed value."""
    candidate = len(buffer) - _window(material) - 1
    if candidate < 0:
        return "", buffer
    cut = _unsplit_cut(buffer, candidate, material)
    if cut < 0:
        # Review (PR 2519, Gitar) shown invalid: text before an open match was already
        # sent; the match waits for its end or the turn's, unbounded by the principal's
        # call (2026-11-21), rescanned only as it doubles and sent if the turn fails.
        return "", buffer
    return _masked(buffer[: cut + 1], material), buffer[cut + 1 :]


async def watched_turn(
    harness: ConversationHarness,
    message: str,
    effort: str | None,
    watcher: asyncio.Task[None],
    *,
    timeout: float,
    interrupt_grace: float = 10,
) -> AsyncIterator[dict[str, Any]]:
    """Bound stalled turns and observe cancellation failures even without new events."""
    iterator = harness.turn(message, effort=effort)
    next_event = asyncio.ensure_future(anext(iterator))
    deadline = time.monotonic() + timeout
    watching = True
    try:
        while True:
            pending = {next_event, watcher} if watching else {next_event}
            done, _ = await asyncio.wait(
                pending,
                timeout=max(0, deadline - time.monotonic()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError("Conversation turn exceeded its time limit")
            if watching and watcher in done:
                watcher.result()
                watching = False
                deadline = min(deadline, time.monotonic() + interrupt_grace)
            if next_event in done:
                try:
                    event = next_event.result()
                except StopAsyncIteration:
                    return
                yield event
                next_event = asyncio.ensure_future(anext(iterator))
    finally:
        next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)


def _session_command(
    order: SessionOrder,
    credential: str,
    row: PinnedCli,
    home: Path,
    binary: Path,
    launcher: Path,
) -> list[str]:
    """Build the isolated command, exposing API keys only through its private home."""
    assert row.run is not None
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
    # Each session command disables built-in tools; only broker tools are registered.
    command = [str(binary), *row.run.session_argv]
    command = credential_command(
        command, home=home, run=row.run, credential=order.credential, secret=credential
    )
    return sandboxed(command, home=home, env=env, launcher=launcher)


async def _restore_checkpoint(
    storage: ObjectStorage,
    checkpoint_digest: str | None,
    home: Path,
    scratch: Path,
    traces: tuple[str, ...],
) -> None:
    """Restore only native trace patterns allowed by the pinned harness registry."""
    if checkpoint_digest:
        restored = scratch / "restore"
        await storage.materialise_dir(checkpoint_digest, restored)
        for pattern in traces:
            for source in restored.glob(pattern):
                stream = open_plain_file(restored, source)
                if stream is None:
                    continue
                target = home / source.relative_to(restored)
                target.parent.mkdir(parents=True, exist_ok=True)
                with stream, target.open("wb") as out:
                    shutil.copyfileobj(stream, out)


async def _watch_interrupt(
    harness: ConversationHarness, broker: Broker, turn_id: str
) -> None:
    """Deliver Stop only to the active turn named by an authorized command."""
    state = await broker.wait_command(
        time.monotonic() + SESSION_LIFETIME_SECONDS, turn_id=turn_id
    )
    if state is not None:
        await harness.turn_ready.wait()
        await asyncio.wait_for(harness.interrupt(), timeout=10)


async def _stream_turn(
    harness: ConversationHarness,
    broker: Broker,
    next_turn: dict[str, Any],
    watcher: asyncio.Task[None],
    material: tuple[str, ...],
    *,
    effort: str | None,
    timeout: float,
    refresh_material: Callable[[], tuple[str, ...]],
    evidence: bool = True,
) -> dict[str, Any]:
    """Stream scrubbed turn events and return its terminal event for checkpointing."""
    turn_id = str(next_turn["turn_id"])
    buffer = ""
    wait = 0  # a held buffer is looked at again once it doubled: linear work in all
    terminal: dict[str, Any] = {
        "kind": "failed",
        "payload": {"error": "Harness ended without completion"},
    }
    message = next_turn["message"]
    if evidence:
        message = (
            f"Active evidence revision: {json.dumps(next_turn['context'])}\n\n{message}"
        )
    try:
        async for event in watched_turn(
            harness,
            message,
            effort,
            watcher,
            timeout=timeout,
        ):
            material = refresh_material()
            if event["kind"] == "text":
                buffer += event["payload"]["text"]
                if len(buffer) < max(wait, _window(material) + 1):
                    continue  # nothing past the window to cut yet
                # A held buffer has no size bound, so its scan runs off the loop, which
                # keeps the watcher, timeout and events live; awaiting it keeps order.
                # Review (PR 2568, Devin) shown invalid: the turn deadline bounds a
                # harness that stops sending; a scan works on text already received,
                # and the deadline resumes at the next event, as when it ran inline.
                prefix, buffer = await asyncio.to_thread(
                    masked_prefix, buffer, material
                )
                held = not prefix and len(buffer) > _window(material)
                # Rescan once the buffer doubles, as rescanning sooner made a long hold
                # quadratic; text after a closed match may wait that long (task-qa.md).
                wait = 2 * len(buffer) if held else 0
                if prefix:
                    await broker.event("text", {"text": prefix}, turn_id)
            elif event["kind"] in ("completed", "failed", "interrupted"):
                terminal = event
            else:
                await broker.event(event["kind"], event["payload"], turn_id)
    except Exception:
        # A turn that fails or times out mid-hold still sends its text, so chat history
        # keeps the answer (2026-11-21, PR 2519).
        # Review (PR 2519, pre-push) shown invalid: an interrupt ends the turn with an
        # `interrupted` event, and CancelledError comes only from shutdown; a send that
        # fails here keeps the original error as its `__context__`.
        if buffer:
            text = await asyncio.to_thread(_masked, buffer, material)
            await broker.event("text", {"text": text}, turn_id)
        raise
    if buffer:
        text = await asyncio.to_thread(_masked, buffer, material)
        await broker.event("text", {"text": text}, turn_id)
    return terminal


async def _publish_checkpoint(
    storage: ObjectStorage,
    home: Path,
    scratch: Path,
    order: SessionOrder,
    harness: ConversationHarness,
    broker: Broker,
    material: tuple[str, ...],
    *,
    thread_id: str | None,
    required: bool = False,
    previous: set[str] | None = None,
) -> None:
    """Retain artifacts before publishing the native thread and cumulative usage."""
    if required and thread_id:
        await _wait_native_change(home, order.cli, material, previous or set())
    saved, artifacts = await checkpoint(
        storage, home, scratch, order.cli, order.model, material
    )
    row = pinned_cli(order.cli)
    assert row is not None and row.run is not None
    native = [
        item
        for item in artifacts
        if item["format"] == "native"
        and (
            not row.run.checkpoint_traces
            or any(
                Path(item["path"]).match(pattern)
                for pattern in row.run.checkpoint_traces
            )
        )
    ]
    resumable = thread_id and bool(native)
    fresh = any(item["digest"] not in (previous or set()) for item in native)
    if required and (not resumable or not fresh):
        raise RuntimeError(
            "Acknowledged turn has no fresh native transcript checkpoint"
        )
    if resumable:
        await broker.event(
            "checkpoint",
            {
                "thread_id": thread_id,
                "digest": saved,
                "artifacts": artifacts,
                "token_totals": harness.usage,
            },
        )


async def _run_turn(
    harness: ConversationHarness,
    broker: Broker,
    next_turn: dict[str, Any],
    *,
    effort: str | None,
    timeout: float,
    material: Callable[[], tuple[str, ...]],
    refresh_material: Callable[[], tuple[str, ...]],
    publish_rotation: Callable[[], Awaitable[None]],
    save_checkpoint: Callable[[bool], Awaitable[None]],
    evidence: bool = True,
) -> None:
    """Stop the native watcher, retain the turn, then publish its terminal event."""
    watcher = asyncio.create_task(
        _watch_interrupt(harness, broker, str(next_turn["turn_id"]))
    )
    try:
        terminal = await _stream_turn(
            harness,
            broker,
            next_turn,
            watcher,
            material(),
            effort=effort,
            timeout=timeout,
            refresh_material=refresh_material,
            evidence=evidence,
        )
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await publish_rotation()
        await save_checkpoint(terminal["kind"] in ("completed", "interrupted"))
        await broker.event(
            terminal["kind"],
            json.loads(_masked(json.dumps(terminal["payload"]), material())),
            str(next_turn["turn_id"]),
        )
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def _recover_session(
    harness: ConversationHarness,
    broker: Broker,
    current: str | None,
    publish_rotation: Callable[[], Awaitable[None]],
    save_checkpoint: Callable[[str | None], Awaitable[None]],
) -> None:
    """Retain partial evidence and mark the turn failed without hiding its exception."""
    await harness.close()
    await publish_rotation()
    error = "Runtime stopped before this turn finished."
    try:
        await save_checkpoint(harness.thread_id)
    except Exception as exc:
        error += " Evidence recovery failed."
        logging.getLogger(__name__).warning(
            "Recovery checkpoint could not be retained (%s)", type(exc).__name__
        )
    try:
        if current:
            await broker.event(
                "failed",
                {"error": error},
                current,
            )
        await broker.event("idle", {})
    except Exception:
        pass


async def run_session(
    order: SessionOrder,
    *,
    secret: str,
    storage: ObjectStorage,
    work: Path,
    binary: Path,
    launcher: Path = SANDBOX,
    on_rotation: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Run turns until idle, checkpointing before exposing each completed answer."""
    envelope = json.loads(secret)
    credential = envelope["credential"]
    material = (
        *credential_material(
            credential, signin=order.credential is CredentialKind.SIGNIN
        ),
        envelope["capability"],
    )
    row = pinned_cli(order.cli)
    root = plugins_root()
    if row is None or row.run is None or root is None:
        raise ValueError("Conversation harness is not installed")
    found = plugin(order.plugin, root)
    if not order.skill_text and found.version != order.plugin_version:
        raise ValueError(
            f"{found.manifest.title} plugin changed; start a new conversation"
        )
    home = plugin_home(work, row, order.credential, credential)
    scratch = Path(tempfile.mkdtemp(prefix="qa-", dir=work.resolve()))
    broker = Broker(order, envelope["capability"])
    current: str | None = None
    seen: set[str] = set()

    listing = listing_row(order.cli)
    rotation: str | None = None
    published_rotation: str | None = None

    def refresh_material() -> tuple[str, ...]:
        """Mask tokens the CLI refreshes as well as the credential it started with."""
        nonlocal material, rotation
        if order.credential is CredentialKind.SIGNIN and listing is not None:
            updated = rotated_signin(listing, home, credential)
            if updated and updated != rotation:
                rotation = updated
                material = (*material, *credential_material(updated, signin=True))
        return material

    async def publish_rotation() -> None:
        """Retain refreshed sign-in on every exit without hiding a runtime failure."""
        nonlocal published_rotation
        refresh_material()
        if rotation and rotation != published_rotation and on_rotation is not None:
            try:
                await on_rotation(rotation)
                published_rotation = rotation
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Conversation sign-in refresh could not be retained (%s)",
                    type(exc).__name__,
                )

    async def tool(name: str, args: dict[str, Any]) -> Any:
        """Only the GE dynamic tool can cross the trusted broker boundary."""
        listed = found.manifest.conversation.operations
        if name != "ge" or args.get("operation") not in listed or current is None:
            raise ValueError(f"Unknown {found.manifest.title} tool")
        return await broker.tool(
            {
                "turn_id": current,
                "name": args["operation"],
                "arguments": args.get("arguments", {}),
            },
        )

    harness = CONVERSATION_HARNESSES[row.name](
        _session_command(order, credential, row, home, binary, launcher),
        tool,
        cwd=str(home),
    )

    previous: set[str] = set()

    async def save_checkpoint(thread_id: str | None, *, required: bool = False) -> None:
        """Checkpoint this session with the credential material retained so far."""
        await _publish_checkpoint(
            storage,
            home,
            scratch,
            order,
            harness,
            broker,
            material,
            thread_id=thread_id,
            required=required,
            previous=previous,
        )

    try:
        await _restore_checkpoint(
            storage,
            order.checkpoint_digest,
            home,
            scratch,
            (*row.run.traces, *row.run.checkpoint_traces),
        )
        thread = await harness.open(
            thread_id=order.thread_id,
            model=order.model,
            instructions=order.skill_text or found.skill_entry.read_text(),
            tools=tool_spec(found.manifest.conversation),
            effort=order.effort,
        )
        harness.usage = dict(order.token_totals)
        idle_since, started = time.monotonic(), time.monotonic()
        while time.monotonic() - started < SESSION_LIFETIME_SECONDS:
            deadline = min(
                idle_since + order.idle_seconds, started + SESSION_LIFETIME_SECONDS
            )
            if await broker.wait_command(deadline) is None:
                break
            next_turn = await broker.post("next")
            if next_turn["command"] == "idle":
                continue
            current = str(next_turn["turn_id"])
            if current in seen:
                raise RuntimeError("Broker replayed a completed turn")
            seen.add(current)
            if next_turn["command"] == "interrupt":
                await broker.event("interrupted", {}, current)
                current = None
                continue

            previous = await _read_native_digests(home, order.cli, refresh_material())
            remaining = SESSION_LIFETIME_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Conversation lifetime expired before claimed turn")
            await _run_turn(
                harness,
                broker,
                next_turn,
                effort=order.effort,
                timeout=min(found.manifest.agent_timeout_sec, remaining),
                material=lambda: material,
                refresh_material=refresh_material,
                publish_rotation=publish_rotation,
                save_checkpoint=lambda required: save_checkpoint(
                    thread, required=required
                ),
                evidence=found.manifest.conversation.evidence,
            )
            current = None
            idle_since = time.monotonic()
        await publish_rotation()
        await broker.event("idle", {})
    except Exception:
        await _recover_session(
            harness, broker, current, publish_rotation, save_checkpoint
        )
        raise
    finally:
        await harness.close()
        await publish_rotation()
        await broker.client.aclose()
        shutil.rmtree(home)
        shutil.rmtree(scratch)


def main() -> int:
    """The existing plugin image dispatches session orders to this entrypoint."""
    from ge_core.adapters.gcs_storage import GcsStorage
    from ge_core.gcp_batch.client import read_secret_version

    order = SessionOrder.model_validate_json(os.environ.pop(SESSION_ORDER_ENV))
    binary = plugin_binary(order.cli, conversational=True)
    if binary is None:
        raise ValueError("The conversation CLI is missing")
    envelope = json.loads(read_secret_version(order.secret_version))

    async def rotated(credential: str) -> None:
        """Retain a CLI refresh in the generation secret for the worker to publish."""
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        try:
            await asyncio.to_thread(
                client.add_secret_version,
                parent=order.secret_version.rsplit("/versions/", 1)[0],
                payload=secretmanager.SecretPayload(
                    data=json.dumps({**envelope, "credential": credential}).encode()
                ),
            )
        finally:
            client.transport.close()

    asyncio.run(
        run_session(
            order,
            secret=json.dumps(envelope),
            on_rotation=rotated,
            storage=GcsStorage(order.cas_bucket, project=order.cas_project),
            work=WORK_DIR,
            binary=binary,
        )
    )
    return 0
