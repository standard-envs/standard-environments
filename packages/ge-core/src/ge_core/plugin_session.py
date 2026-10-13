"""Trusted conversation broker around an isolated, warm Codex App Server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ge_core.cli_listing import listing_row, rotated_signin
from ge_core.conversation import CONVERSATION_HARNESSES
from ge_core.pinned_clis import child_env, make_home, pinned_cli, plain_file
from ge_core.plugin_exec import (
    SANDBOX,
    SANDBOX_PATH,
    WORK_DIR,
    CredentialKind,
    _clear_cut,
    _converter,
    _mask_stream,
    _masked,
    credential_material,
    sandboxed,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import plugin, plugins_root

SESSION_ORDER_ENV = "GE_PLUGIN_SESSION_ORDER"
TOOLS = (
    "context",
    "run",
    "trials",
    "task_files",
    "task_file",
    "analysis_files",
    "analysis_file",
    "trial_files",
    "trial_file",
    "prompts",
    "read_prompt",
    "prepare_proposal",
)
TOOL_SPEC = [
    {
        "type": "function",
        "name": "ge",
        "description": (
            "Read explicitly selected GE evidence or prepare an isolated prompt "
            "proposal. Call context first. File tools take the matching task_id, "
            "trial_id or analysis_id and path; listings accept offset or directory; "
            "text reads accept offset/search. prepare_proposal requires request_id "
            "UUID, rationale and changes containing path, base_digest and full "
            "content. No tool approves or launches changes. "
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": list(TOOLS)},
                "arguments": {"type": "object"},
            },
            "required": ["operation", "arguments"],
            "additionalProperties": False,
        },
    }
]


class SessionOrder(BaseModel):
    """A worker-issued generation order; secrets travel only through Secret Manager."""

    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    generation: int = Field(ge=1)
    api_url: str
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


class Broker:
    """Retry transport failures with stable event IDs and bounded request timeouts."""

    def __init__(self, order: SessionOrder, token: str) -> None:
        """Keep the capability solely in the trusted parent process."""
        self.client = httpx.AsyncClient(
            base_url=f"{order.api_url.rstrip('/')}/task-qa/runtime/{order.session_id}/{order.generation}/",
            headers={"X-QA-Capability": token},
            timeout=120,
        )

    async def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        """Only ambiguous transport and server failures are retried."""
        for attempt in range(4):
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
                if attempt == 3:
                    raise
                await asyncio.sleep(2**attempt)
        raise RuntimeError("Broker retry exhausted")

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


async def checkpoint(
    storage: ObjectStorage,
    home: Path,
    scratch: Path,
    cli: str,
    model: str,
    material: tuple[str, ...],
) -> tuple[str, list[dict[str, Any]]]:
    """Retain only masked native rollout files and Harbor's ATIF conversions."""
    row = pinned_cli(cli)
    assert row is not None and row.run is not None
    kept = Path(tempfile.mkdtemp(prefix="checkpoint-", dir=scratch))
    artifacts: list[dict[str, Any]] = []
    convert = _converter(row.run, model, scratch)
    try:
        for pattern in row.run.traces:
            for source in home.glob(pattern):
                if not plain_file(home, source):
                    continue
                relative = source.relative_to(home)
                target = kept / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with (
                    source.open(encoding="utf-8", errors="replace") as source_file,
                    target.open("w") as target_file,
                ):
                    _mask_stream(source_file, target_file, material)
                stored = await storage.put_file(
                    target, expected_digest=file_digest(target)
                )
                artifacts.append(
                    {
                        "path": str(relative),
                        "digest": stored.digest,
                        "format": "native",
                        "size_bytes": target.stat().st_size,
                    }
                )
                if convert:
                    info = target.stat()
                    try:
                        atif = await asyncio.to_thread(
                            convert, target, (info.st_dev, info.st_ino)
                        )
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "ATIF conversion failed; retaining native checkpoint"
                        )
                        atif = None
                    if atif:
                        retained_atif = kept / (str(relative) + ".atif.json")
                        shutil.copyfile(atif, retained_atif)
                        stored_atif = await storage.put_file(
                            atif, expected_digest=file_digest(atif)
                        )
                        artifacts.append(
                            {
                                "path": str(relative) + ".atif.json",
                                "digest": stored_atif.digest,
                                "format": "atif",
                                "size_bytes": atif.stat().st_size,
                            }
                        )
                        shutil.rmtree(atif.parent)
        saved = await storage.put_dir_layered(kept)
        return saved.digest, artifacts
    finally:
        shutil.rmtree(kept)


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
    found = plugin("task-qa", root)
    if not order.skill_text and found.version != order.plugin_version:
        raise ValueError("Task QA plugin changed; start a new conversation")
    home = make_home(
        work, row, credential if order.credential is CredentialKind.SIGNIN else None
    )
    scratch = Path(tempfile.mkdtemp(prefix="qa-", dir=work.resolve()))
    broker = Broker(order, envelope["capability"])
    current: str | None = None
    seen: set[str] = set()

    listing = listing_row(order.cli)
    rotation: str | None = None

    def refresh_material() -> None:
        """Mask tokens the CLI refreshes as well as the credential it started with."""
        nonlocal material, rotation
        if order.credential is CredentialKind.SIGNIN and listing is not None:
            updated = rotated_signin(listing, home, credential)
            if updated and updated != rotation:
                rotation = updated
                material = (*material, *credential_material(updated, signin=True))

    async def tool(name: str, args: dict[str, Any]) -> Any:
        """Only the GE dynamic tool can cross the trusted broker boundary."""
        if name != "ge" or args.get("operation") not in TOOLS or current is None:
            raise ValueError("Unknown Task QA tool")
        return await broker.post(
            "tools",
            {
                "turn_id": current,
                "name": args["operation"],
                "arguments": args.get("arguments", {}),
            },
        )

    env = {**child_env(row, home), "PATH": SANDBOX_PATH}
    command = [str(binary), *row.run.session_argv]
    if order.credential is CredentialKind.API_KEY:
        if not row.run.api_key_env:
            raise ValueError("This harness does not accept API keys")
        key = home / ".plugin-api-key"
        key.write_text(credential)
        key.chmod(0o600)
        command = [
            "/bin/sh",
            "-c",
            'export "$0=$(cat "$HOME/.plugin-api-key")"; exec "$@"',
            row.run.api_key_env,
            *command,
        ]
    harness = CONVERSATION_HARNESSES[order.cli](
        sandboxed(command, home=home, env=env, launcher=launcher), tool, cwd=str(home)
    )
    try:
        if order.checkpoint_digest:
            restored = scratch / "restore"
            await storage.materialise_dir(order.checkpoint_digest, restored)
            for source in restored.rglob("*.jsonl"):
                if plain_file(restored.resolve(), source.absolute()):
                    relative = source.relative_to(restored)
                    if relative.parts[:2] != (".codex", "sessions"):
                        raise ValueError("Unexpected file in conversation checkpoint")
                    target = home / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
        thread = await harness.open(
            thread_id=order.thread_id,
            model=order.model,
            instructions=order.skill_text or found.skill_entry.read_text(),
            tools=TOOL_SPEC,
        )
        harness.usage = dict(order.token_totals)
        idle_since, started = time.monotonic(), time.monotonic()
        while time.monotonic() - started < 6600:
            next_turn = await broker.post("next")
            if next_turn["command"] == "idle":
                if time.monotonic() - idle_since >= order.idle_seconds:
                    break
                await asyncio.sleep(2)
                continue
            current = str(next_turn["turn_id"])
            if current in seen:
                raise RuntimeError("Broker replayed a completed turn")
            seen.add(current)
            if next_turn["command"] == "interrupt":
                await broker.event("interrupted", {}, current)
                current = None
                continue

            async def watch_interrupt() -> None:
                """A browser cancellation reaches the active native
                turn while it works."""
                while True:
                    await asyncio.sleep(2)
                    state = await broker.post("next")
                    if state["command"] == "interrupt":
                        await harness.interrupt()
                        return

            watcher = asyncio.create_task(watch_interrupt())
            buffer = ""
            terminal: dict[str, Any] = {
                "kind": "failed",
                "payload": {"error": "Harness ended without completion"},
            }
            try:
                message = (
                    f"Active evidence revision: {json.dumps(next_turn['context'])}\n\n"
                    f"{next_turn['message']}"
                )
                async for event in harness.turn(message, effort=order.effort):
                    refresh_material()
                    if watcher.done():
                        watcher.result()
                    if event["kind"] == "text":
                        buffer += event["payload"]["text"]
                        cut = _clear_cut(
                            buffer,
                            max(
                                0,
                                len(buffer)
                                - max(1024, max(map(len, material), default=0)),
                            ),
                            material,
                        )
                        if cut:
                            await broker.event(
                                "text",
                                {"text": _masked(buffer[:cut], material)},
                                current,
                            )
                            buffer = buffer[cut:]
                    elif event["kind"] in ("completed", "failed", "interrupted"):
                        terminal = event
                    else:
                        await broker.event(event["kind"], event["payload"], current)
                if buffer:
                    await broker.event(
                        "text", {"text": _masked(buffer, material)}, current
                    )
                if rotation and on_rotation is not None:
                    await on_rotation(rotation)
                saved, artifacts = await checkpoint(
                    storage, home, scratch, order.cli, order.model, material
                )
                await broker.event(
                    "checkpoint",
                    {
                        "thread_id": thread,
                        "digest": saved,
                        "artifacts": artifacts,
                        "token_totals": harness.usage,
                    },
                )
                await broker.event(
                    terminal["kind"],
                    json.loads(_masked(json.dumps(terminal["payload"]), material)),
                    current,
                )
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            current = None
            idle_since = time.monotonic()
        await broker.event("idle", {})
    except Exception:
        await harness.close()
        refresh_material()
        try:
            saved, artifacts = await checkpoint(
                storage, home, scratch, order.cli, order.model, material
            )
            if harness.thread_id:
                await broker.event(
                    "checkpoint",
                    {
                        "thread_id": harness.thread_id,
                        "digest": saved,
                        "artifacts": artifacts,
                        "token_totals": harness.usage,
                    },
                )
            if current:
                await broker.event(
                    "failed",
                    {"error": "Runtime stopped; retained evidence is available."},
                    current,
                )
            await broker.event("idle", {})
        except Exception:
            pass
        raise
    finally:
        await harness.close()
        await broker.client.aclose()
        shutil.rmtree(home)
        shutil.rmtree(scratch)


def main() -> int:
    """The existing plugin image dispatches session orders to this entrypoint."""
    from ge_core.adapters.gcs_storage import GcsStorage
    from ge_core.gcp_batch.client import read_secret_version

    order = SessionOrder.model_validate_json(os.environ.pop(SESSION_ORDER_ENV))
    binary = Path("/opt/ge/conversation-clis") / order.cli
    if not binary.is_file():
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
