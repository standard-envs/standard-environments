"""One live stream per tab: subject names only, never data; every re-read goes
through REST and its own read rule."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from ge_api.db.session import get_sessionmaker
from ge_api.deps import CurrentUser, get_services
from ge_api.services.live_changes import (
    BATCH_SECONDS,
    held_with_guarded,
    live_wakes,
    notify_stream_retirement,
    privileged_subjects,
    readable_subjects,
    refresh_privileged_subjects,
)
from ge_core.ports.identity import IdentityUnavailable, Principal

router = APIRouter(prefix="/live", tags=["live"])
logger = logging.getLogger(__name__)
_AUTH_RETRY_SECONDS = 30.0
_AUTH_RETRY_MAX_SECONDS = 120.0


@router.get("/stream")
async def stream_changes(
    request: Request,
    principal: CurrentUser,
    s: Annotated[list[str] | None, Query()] = None,
    retire: UUID | None = None,
    drain: bool = False,
) -> StreamingResponse:
    """Send each batch of changed subjects, and `resync` after notices may be lost."""
    # Review note: no per-user stream cap. A tab keeps its one stream while hidden
    # (2026-11-06); production serves HTTP/2, so tabs share a connection, and no
    # socket or task exhaustion was measured; a cap needs that reason.
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    headers = dict(request.headers)
    # Resource access is admitted at subscribe; owner, operator and guarded subjects
    # revalidate before changed frames, and every content re-read goes through REST.
    async with factory() as db:
        subjects = await readable_subjects(db, principal, s or ())

    async def current_principal(user_id: str) -> Principal | None:
        """Reauthenticate the presented credential for the original account."""
        identity = get_services(request).identity
        authenticate = getattr(
            identity, "authenticate_for_stream", identity.authenticate
        )
        current = await authenticate(headers)
        return current if current is not None and current.user_id == user_id else None

    async def frames() -> AsyncIterator[str]:
        """Deliver public wakes and heartbeats during privileged verification."""
        # polling-allowed: event-batch stream_changes.frames one hold per data frame
        shutdown: asyncio.Event | None = getattr(
            request.app.state, "stream_shutdown", None
        )
        if shutdown is not None and shutdown.is_set():
            return
        stream_id = str(uuid4())
        with live_wakes.subscribe(
            subjects, user_id=principal.user_id, stream_id=stream_id
        ) as live:

            async def request_retirement() -> None:
                """Publish the marker only after this replacement is listening."""
                if retire is None or not live.safe_to_end:
                    return
                try:
                    async with factory() as db:
                        await notify_stream_retirement(db, principal.user_id, retire)
                        if live.safe_to_end:
                            await db.commit()
                except Exception:
                    logger.warning(
                        "Could not request live stream retirement", exc_info=True
                    )

            async def reauthenticate(
                delivering: frozenset[str] = frozenset(),
            ) -> frozenset[str] | None:
                """Retry unavailable identity checks with bounded failure backoff."""
                # polling-allowed: retry stream_changes.frames.reauthenticate backoff
                delay = _AUTH_RETRY_SECONDS
                while True:
                    try:
                        async with factory() as db:
                            return await refresh_privileged_subjects(
                                db,
                                principal,
                                live.subjects,
                                current_principal,
                                delivering,
                            )
                    except IdentityUnavailable:
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, _AUTH_RETRY_MAX_SECONDS)

            async def current_account() -> Principal | None:
                """Check the admitted account independently of credential discovery."""
                current = await get_services(request).identity.principal_for(
                    principal.user_id
                )
                return (
                    current
                    if current is not None and current.user_id == principal.user_id
                    else None
                )

            retirement = asyncio.create_task(request_retirement()) if retire else None
            auth: asyncio.Task[frozenset[str] | None] | None = asyncio.create_task(
                reauthenticate()
            )
            account: asyncio.Task[Principal | None] | None = None
            check_account = bool(privileged_subjects(subjects))
            public_pending: set[str] = set()
            public_active: set[str] = set()
            public_pending_resync = public_active_resync = False
            deferred_public_resync = False
            wake: asyncio.Task[bool] | None = None
            batch: asyncio.Task[None] | None = None
            stop: asyncio.Task[bool] | None = (
                asyncio.create_task(shutdown.wait()) if shutdown is not None else None
            )
            initial = True
            ready = False
            limited_ready = False
            pending: set[str] = set()
            active: set[str] = set()
            pending_resync = active_resync = False
            try:
                if shutdown is not None and shutdown.is_set():
                    return
                if drain:
                    yield f"event: stream\ndata: {stream_id}\n\n"
                while not await request.is_disconnected() and not (
                    shutdown is not None and shutdown.is_set()
                ):
                    wake = asyncio.create_task(live.wake.wait())
                    waits: set[asyncio.Task] = {wake}
                    if stop is not None:
                        waits.add(stop)
                    if auth is not None:
                        waits.add(auth)
                    if account is not None:
                        waits.add(account)
                    if batch is not None:
                        waits.add(batch)
                    done, _ = await asyncio.wait(
                        waits, return_when=asyncio.FIRST_COMPLETED
                    )
                    if stop is not None and stop in done:
                        return
                    if batch is not None and batch in done:
                        batch.result()
                        batch = None
                    if wake not in done:
                        wake.cancel()
                        await asyncio.gather(wake, return_exceptions=True)
                    changed: list[str] = []
                    resync = heartbeat = False
                    if wake in done:
                        live.wake.clear()
                        changed, resync, heartbeat = live.take()
                    wake = None
                    private = privileged_subjects(live.subjects)
                    held = private | held_with_guarded(changed)
                    public = set(changed) - held
                    pending.update(set(changed) & held)
                    if check_account or batch is not None:
                        public_pending.update(public)
                        public.clear()
                    else:
                        public.update(public_pending)
                        public_pending.clear()
                    # Review finding (a resync skips the guarded check) shown invalid:
                    # every stream gets the same empty resync after a listener gap,
                    # changed or not, and the read it starts asks for access.
                    public_resync = resync and bool(live.subjects - private)
                    if check_account:
                        public_pending_resync |= public_resync
                        public_resync = False
                    pending_resync |= resync and bool(private)
                    messages: list[str] = []
                    ready_before_auth = ready
                    if auth is not None and auth in done:
                        current = auth.result()
                        auth = None
                        live_wakes.restrict(live, current or frozenset())
                        pending.intersection_update(live.subjects)
                        if initial:
                            initial = False
                            if not ready or limited_ready:
                                admitted = json.dumps(sorted(live.subjects))
                                messages.append(f"event: ready\ndata: {admitted}\n\n")
                                ready = True
                                limited_ready = False
                        else:
                            active.intersection_update(live.subjects)
                            if active_resync and live.subjects:
                                messages.append("event: resync\ndata: {}\n\n")
                                deferred_public_resync = False
                            elif active:
                                if batch is not None:
                                    pending.update(active)
                                else:
                                    public.update(active)
                            active.clear()
                            active_resync = False
                        public.intersection_update(live.subjects)
                        public_resync &= bool(live.subjects)
                        # Review finding shown invalid: a re-check keeps every public
                        # subject or returns None, so an empty set is the one case with
                        # no audience, and besides the account refusal, which clears the
                        # flag itself, this narrowing is the only place subjects shrink.
                        deferred_public_resync &= bool(live.subjects)
                        public_pending.intersection_update(live.subjects)
                        public_active.intersection_update(live.subjects)
                    if account is not None and account in done:
                        current_account_principal = account.result()
                        account = None
                        if current_account_principal is None:
                            messages.clear()
                            public.clear()
                            public_resync = False
                            ready = ready_before_auth
                            live_wakes.restrict(live, frozenset())
                            pending.clear()
                            active.clear()
                            public_pending.clear()
                            public_active.clear()
                            public_pending_resync = public_active_resync = False
                            deferred_public_resync = False
                            if auth is not None:
                                auth.cancel()
                                await asyncio.gather(auth, return_exceptions=True)
                                auth = None
                            if not ready or limited_ready:
                                messages.append("event: ready\ndata: []\n\n")
                                ready = True
                                limited_ready = False
                        else:
                            if batch is not None:
                                public_pending.update(public_active & live.subjects)
                            else:
                                public.update(public_active & live.subjects)
                            if public_active_resync and live.subjects:
                                deferred_public_resync = True
                            public_active.clear()
                            public_active_resync = False
                    if (
                        check_account
                        and account is None
                        and batch is None
                        and (public_pending or public_pending_resync)
                    ):
                        public_active, public_pending = public_pending, set()
                        public_active_resync, public_pending_resync = (
                            public_pending_resync,
                            False,
                        )
                        account = asyncio.create_task(current_account())
                    if not ready and (
                        heartbeat
                        or public
                        or public_active
                        or public_resync
                        or public_active_resync
                    ):
                        safe = live.subjects - privileged_subjects(live.subjects)
                        messages.append(
                            f"event: ready\ndata: {json.dumps(sorted(safe))}\n\n"
                        )
                        ready = limited_ready = True
                    if auth is None and batch is None and (pending or pending_resync):
                        active, pending = pending, set()
                        active_resync, pending_resync = pending_resync, False
                        auth = asyncio.create_task(reauthenticate(frozenset(active)))
                    if heartbeat:
                        messages.append("event: heartbeat\ndata: {}\n\n")
                    if deferred_public_resync and (
                        heartbeat or (auth is None and not pending_resync)
                    ):
                        public_resync = True
                        deferred_public_resync = False
                    if public_resync:
                        messages.append("event: resync\ndata: {}\n\n")
                    elif public:
                        messages.append(f"data: {json.dumps(sorted(public))}\n\n")
                    for message in messages:
                        yield message
                        if message.startswith("data:") and BATCH_SECONDS > 0:
                            batch = asyncio.create_task(asyncio.sleep(BATCH_SECONDS))
                    if (
                        live.retiring
                        and live.safe_to_end
                        and not live.changed
                        and not live.resync
                        and not pending
                        and not active
                        and not public_pending
                        and not public_active
                        and not pending_resync
                        and not active_resync
                        and not public_pending_resync
                        and not public_active_resync
                        and not deferred_public_resync
                        and auth is None
                        and account is None
                        and batch is None
                    ):
                        yield "event: end\ndata: {}\n\n"
                        return
            finally:
                tasks = [
                    task
                    for task in (wake, auth, account, batch, retirement, stop)
                    if task is not None
                ]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )
